"""Private Chrome fixture bridge. Keeps Chrome IPC outside the MCP tool catalog."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import struct
import threading
import time
from urllib.parse import urlsplit

from .browser import BrowserError, _hostname
from .endpoint import ENDPOINT
from .policy_loader import redact_text
from .tab_leases import TabError, TabLeases, physical_point


MAX_FRAME = 64 * 1024
INSTANCE_FILE = "instance.json"
_FIELDS = {
    "hello": {"secret"},
    "claim": {"pairing", "tab", "origin", "document"},
    "resume": {"lease", "tab", "origin", "document"},
    "poll": set(),
    "reply": {"request", "result"},
    "revoke": set(),
    "bind_reply": {"request", "code"},
    "document_lost": {"tab", "origin"},
    "document_ready": {"tab", "origin", "document"},
}
_BIND_ERRORS = frozenset({"tab_pairing_denied", "foreground_changed", "browser_disconnected",
                          "viewport_unverified"})
TAB_BRIDGE_LOST = "tab_bridge_lost"


def _restrict_to_current_user(path):
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;FA;;;{win32security.ConvertSidToStringSid(user)})", 1,
    )
    win32security.SetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, descriptor.GetSecurityDescriptorDacl(), None,
    )


def write_instance_file(directory, payload):
    """Write the Native Host descriptor with a current-user-only DACL."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / INSTANCE_FILE
    temporary = directory / f"instance-{secrets.token_hex(8)}.tmp"
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        _restrict_to_current_user(temporary)
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                return path
            except OSError:
                # The Host may still be reading the previous descriptor.
                if attempt == 19:
                    raise
                time.sleep(.05)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def encode(value):
    body = json.dumps(value, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(body) <= MAX_FRAME:
        raise TabError("tab_protocol_error")
    return struct.pack("<I", len(body)) + body


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _invalid_constant(_):
    raise ValueError("non-finite JSON number")


def decode(body):
    try:
        if not 0 < len(body) <= MAX_FRAME:
            raise ValueError
        message = json.loads(body.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant)
        if (not isinstance(message, dict) or type(message.get("v")) is not int or message["v"] != 1
                or not isinstance(message.get("type"), str)
                or message["type"] not in _FIELDS
                or set(message) != _FIELDS[message["type"]] | {"v", "type"}):
            raise ValueError
        for key, value in message.items():
            if key in {"secret", "pairing", "lease", "document", "origin", "request", "code"}:
                if not isinstance(value, str) or not 0 < len(value) <= 256:
                    raise ValueError
            elif key == "tab" and (type(value) is not int or not 0 <= value < 2**31):
                raise ValueError
            elif key == "result" and not isinstance(value, dict):
                raise ValueError
        return message
    except (ValueError, RecursionError):
        raise TabError("tab_protocol_error") from None


class PrivateTabBridge:
    """One browser connection and one outstanding, correlated DOM read."""

    def __init__(self, origin, title, *, browser="chrome"):
        parsed = urlsplit(origin)
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
                or parsed.port == ENDPOINT.bind_port or origin != f"http://{ENDPOINT.bind_host}:{parsed.port}"
                or not re.fullmatch(r"Gemini Tab Fixture [a-f0-9]{24}", title)):
            raise ValueError("Phase 2A requires a dedicated loopback fixture and unique title.")
        self.origin, self.title = origin, title
        if browser not in {"chrome", "edge"}:
            raise ValueError("The private fixture requires Chrome or Edge.")
        self.fixture_browser = browser
        self.origins = frozenset((origin,))
        self._initialize()

    def accepts_browser(self, browser):
        return browser is not None and browser.family == self.fixture_browser

    def _initialize(self):
        self.name = r"\\.\pipe\GeminiTab-" + secrets.token_hex(16)
        self.epoch = self.name.rsplit("-", 1)[-1]
        self.secret = secrets.token_urlsafe(32)
        self.leases = TabLeases()
        self.changed = threading.Condition(self.leases.lock)
        self.bind_request = None
        self.bind_error = None
        self.pending = None
        self.snapshot_id = None
        self.snapshot_lease = None
        self.refs = frozenset()
        self.snapshot_time = 0
        self.snapshot_title = None
        self.waiting_token = None

    def message(self, connection, message, *, browser=None):
        kind = message["type"]
        with self.changed:
            if kind in {"claim", "resume"}:
                args = (connection, message["tab"], message["origin"], message["document"])
                if kind == "claim":
                    lease = self.leases.claim(message["pairing"], *args, browser=browser)
                else:
                    lease = self.leases.resume(message["lease"], *args, browser=browser)
                self.bind_request = None
                self.bind_error = None
                self.changed.notify_all()
                return {"lease": lease.token}
            if kind == "revoke":
                self.leases.revoke(connection=connection)
                self.bind_request = None
                self.bind_error = None
                self.changed.notify_all()
                return {}
            if kind == "bind_reply":
                request = self.bind_request
                code = message["code"]
                if request is None or request["id"] != message["request"]:
                    raise TabError("tab_protocol_error")
                if code not in _BIND_ERRORS:
                    raise TabError("tab_protocol_error")
                self.bind_error = code
                self.changed.notify_all()
                return {}
            if kind in {"document_lost", "document_ready"}:
                updated = self.leases.document_changed(
                    connection, message["tab"], message["origin"], message.get("document"),
                )
                self.changed.notify_all()
                return {"generation": updated.generation}
            lease = None
            if self.leases.lease is not None and self.leases.lease.connection == connection:
                lease = self.leases.current(connection)
            request = self.pending
            if kind == "poll":
                if lease is None:
                    pending = self.bind_request
                    if pending and not pending["sent"]:
                        pending["sent"] = True
                        return {"request": pending["id"], "op": "bind",
                                "pairing": pending["pairing"], "origin": pending["origin"]}
                    return {}
                if request and request["lease"] == lease and not request["sent"]:
                    request["sent"] = True
                    return {"request": request["id"], "op": request["op"], **request["args"]}
                return {}
            if lease is None:
                raise TabError("tab_protocol_error")
            if (kind == "reply" and request and request["lease"] == lease and request["sent"]
                    and request["id"] == message["request"] and "result" not in request):
                request["result"] = message["result"]
                self.changed.notify_all()
                return {}
            raise TabError("tab_protocol_error")

    def request_bind(self, task, transport, window_lease, origin, expires, mcp_session=None, *,
                     browser=None, timeout=6.0):
        """Offer a lease and wait for the connected companion to claim it silently."""
        with self.changed:
            pairing = self.leases.offer(task, transport, window_lease, origin, expires, mcp_session,
                                        browser=browser)
            token = self.leases.lease.token
            request = {"id": secrets.token_hex(12), "pairing": pairing, "origin": origin, "sent": False}
            self.bind_request = request
            self.bind_error = None
            self.changed.notify_all()
            end = time.monotonic() + timeout
            try:
                while True:
                    if self.leases.stopped:
                        raise TabError("emergency_stop")
                    if self.bind_error:
                        raise TabError(self.bind_error)
                    lease = self.leases.lease
                    if lease and lease.token == token and lease.connection is not None:
                        return token
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise TabError("tab_bind_timeout")
                    self.changed.wait(min(remaining, .05))
            finally:
                if self.bind_request is request:
                    self.bind_request = None
                lease = self.leases.lease
                if lease and lease.token == token and lease.connection is None:
                    self.leases.revoke(transport=transport, task=task)
                self.changed.notify_all()

    def extension_closed(self):
        """Fail a pending silent bind instead of waiting for its timeout."""
        with self.changed:
            lease = self.leases.lease
            if (self.bind_request is not None and self.bind_error is None
                    and (lease is None or lease.connection is None)):
                self.bind_error = TAB_BRIDGE_LOST
                self.changed.notify_all()

    def rpc(self, lease, op, **args):
        with self.changed:
            if self.pending:
                raise TabError("tab_lease_busy")
            request = {"lease": lease, "op": op, "args": args, "id": secrets.token_hex(12), "sent": False}
            self.pending = request
            end = time.monotonic() + 2
            try:
                while True:
                    if self.leases.current() != lease:
                        raise TabError("stale_observation")
                    if lease.document is None:
                        raise TabError("stale_observation")
                    if "result" in request:
                        result = request["result"]
                        title = result.get("title")
                        if (result.get("document") != lease.document or not isinstance(title, str)
                                or not 0 < len(title) <= 200 or (self.title is not None and title != self.title)):
                            raise TabError("viewport_unverified")
                        return result
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise TabError("tab_bridge_timeout")
                    self.changed.wait(min(remaining, .05))
            finally:
                self.pending = None

    def snapshot(self, lease):
        result = self.rpc(lease, "snapshot")
        rows = result.get("elements")
        if not isinstance(rows, list) or len(rows) > 64:
            raise TabError("tab_protocol_error")
        elements = []
        for index, row in enumerate(rows, 1):
            ref = f"e{index}"
            if (not isinstance(row, dict) or row.get("element_ref") != ref
                    or row.get("role") != "button" or not isinstance(row.get("name"), str)):
                raise TabError("tab_protocol_error")
            elements.append({"element_ref": ref, "role": "button", "name": redact_text(row["name"][:160])})
        with self.changed:
            if self.leases.current() != lease:
                raise TabError("tab_lease_revoked")
            self.snapshot_id = secrets.token_urlsafe(16)
            self.snapshot_lease = lease
            self.snapshot_time = time.monotonic()
            self.refs = frozenset(row["element_ref"] for row in elements)
            self.snapshot_title = result["title"]
            return {"snapshot_id": self.snapshot_id, "elements": elements}

    def target(self, lease, snapshot_id, ref, rect):
        self.check_snapshot(lease, snapshot_id, ref)
        result = self.rpc(lease, "target", ref=ref)
        if result.get("active") is not True or result["title"] != self.snapshot_title:
            raise TabError("viewport_unverified")
        point = physical_point(rect, result.get("viewport"), result.get("point"))
        return point, result

    def check_snapshot(self, lease, snapshot_id, ref):
        if (self.snapshot_id != snapshot_id or self.snapshot_lease != lease
                or time.monotonic() - self.snapshot_time >= 20 or ref not in self.refs):
            raise TabError("stale_observation")

    @contextmanager
    def listen(self):
        from .tab_pipe import PipeServer

        with PipeServer(self):
            yield


class RealTabBridge(PrivateTabBridge):
    """Opt-in browser bridge for exact HTTPS origins."""

    def __init__(self, origins, directory):
        if not isinstance(origins, list) or not origins or len(origins) > 32:
            raise ValueError("real_tab_allowed_origins requires 1–32 exact HTTPS origins.")
        for origin in origins:
            try:
                if not isinstance(origin, str) or origin != f"https://{_hostname(urlsplit(origin).hostname or '')}":
                    raise ValueError
            except (ValueError, BrowserError):
                raise ValueError("real_tab_allowed_origins requires exact HTTPS DNS origins.") from None
        self.origins = frozenset(origins)
        self.directory = directory
        self.title = None
        self._initialize()

    def accepts_browser(self, browser):
        return browser is not None and browser.family in {"chrome", "edge"}

    @contextmanager
    def listen(self):
        directory = self.directory.absolute()
        if directory.resolve() != directory:
            raise ValueError("The Native Host instance directory cannot be redirected.")
        directory.mkdir(exist_ok=True)
        descriptor = directory / INSTANCE_FILE
        if descriptor.exists():
            try:
                previous = json.loads(descriptor.read_text(encoding="utf-8"))
                owner = int(previous.get("pid", 0))
            except (OSError, ValueError):
                owner = 0
            if owner and owner != os.getpid():
                try:
                    os.kill(owner, 0)
                except OSError:
                    owner = 0
            if owner:
                raise RuntimeError("Another V2 bridge instance owns the Native Host descriptor.")
        with super().listen():
            write_instance_file(directory, {"pipe": self.name, "secret": self.secret,
                                            "pid": os.getpid(), "epoch": self.epoch})
            try:
                yield
            finally:
                descriptor.unlink(missing_ok=True)
