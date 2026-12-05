"""Sandboxed Playwright browser with a restricted network proxy."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import secrets
import select
import socket
import ssl
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from email.message import Message
from email.utils import collapse_rfc2231_value
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Literal
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

from .worker_job import current_job, guard_worker


_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_PRIVATE_BROWSER_SUFFIXES = {"home", "lan", "test", "invalid", "example"}
_DNS_CHECKS = threading.BoundedSemaphore(4)
_ACTION_ROLES = frozenset({
    "button", "checkbox", "link", "menuitem", "option", "radio", "switch", "tab", "treeitem",
})
SNAPSHOT_TEXT_ROLES = frozenset({
    "alert", "button", "cell", "columnheader", "heading", "link", "listitem", "paragraph", "rowheader", "status",
})
# Only roles that are actionable or carry meaningful page semantics enter the
# compact element table. Pure layout wrappers are deliberately omitted.
_SNAPSHOT_ROLES = frozenset({
    *_ACTION_ROLES, "textbox", "searchbox", "combobox", "spinbutton", "heading", "alert", "status",
    "cell", "columnheader", "rowheader", "paragraph", "listitem", "article", "table", "row",
})
_REF_LIMIT = 64
_SNAPSHOT_TTL = 20.0
_PASSWORD_AUTOCOMPLETE = frozenset({
    "current-password", "new-password", "one-time-code", "webauthn",
})
_PUBLIC_NODE_TEXT = r"""element => {
    const excluded = 'form,input,textarea,select,option,[contenteditable],[role="textbox"],' +
        '[role="combobox"],[role="searchbox"],[role="spinbutton"],[aria-hidden="true"],[hidden],iframe';
    if (element.ownerDocument !== document || element.getRootNode() !== document ||
        element.closest(excluded) || element.querySelector('input,textarea,select,[contenteditable]')) {
        return {status: 'protected'};
    }
    const exposed = (node, rect) => {
        const left = Math.max(rect.left, 0), top = Math.max(rect.top, 0);
        const right = Math.min(rect.right, innerWidth), bottom = Math.min(rect.bottom, innerHeight);
        if (left >= right || top >= bottom) return false;
        const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
        return !!hit && node.contains(hit);
    };
    const shown = node => {
        for (let current = node; current; current = current.parentElement) {
            const style = getComputedStyle(current);
            if (style.visibility !== 'visible' || style.display === 'none' ||
                style.contentVisibility === 'hidden' || Number(style.opacity) === 0) return false;
        }
        return true;
    };
    if (!shown(element) || !Array.from(element.getClientRects()).some(rect => exposed(element, rect))) {
        return {status: 'not_visible'};
    }
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    const values = [];
    let limit = 512, scanned = 0, node;
    while ((node = walker.nextNode())) {
        if (++scanned > 256 || limit <= 0) return {status: 'ok', text: values.join(' '), truncated: true};
        const parent = node.parentElement;
        if (!parent || parent.closest(excluded) || !shown(parent)) continue;
        const range = document.createRange();
        range.setStart(node, 0);
        range.setEnd(node, Math.min(node.length, limit));
        if (!Array.from(range.getClientRects()).some(rect => exposed(element, rect))) continue;
        const value = node.data.slice(0, limit).trim();
        if (value) values.push(value);
        if (node.length > limit) return {status: 'ok', text: values.join(' '), truncated: true};
        limit -= node.length;
    }
    return {status: 'ok', text: values.join(' '), truncated: false};
}"""
_FORM_FIELD = re.compile(
    r'^(\s*)- (textbox|searchbox|combobox|spinbutton)\b(?: ("(?:[^"\\]|\\.)*"))?'
)
_FORM_ENTRY = (
    'input:not([type="hidden"]), textarea, [contenteditable], [role="textbox"], '
    '[role="combobox"], [role="searchbox"], [role="spinbutton"]'
)
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_FAKE_IP_RANGE = ipaddress.ip_network("198.18.0.0/15")
_FAKE_IP_MESSAGE = (
    "The local DNS resolver returned a proxy Fake-IP address. "
    "Configure the proxy to return real public DNS addresses for this host "
    "and enforce public-only destinations at the proxy before retrying."
)
_DOWNLOAD_LIMIT = 25 * 1024 * 1024
_FILE_SUFFIXES = frozenset({
    ".csv", ".docx", ".gif", ".jpeg", ".jpg", ".json", ".pdf", ".png", ".pptx", ".txt", ".webp", ".xlsx", ".zip",
})
_CREDENTIAL_ENTRY = """element => {
    const type = (element.getAttribute('type') || '').toLowerCase();
    const auto = (element.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/);
    return ['password', 'file', 'hidden'].includes(type) || auto.some(token =>
        ['username', 'current-password', 'new-password', 'one-time-code', 'webauthn'].includes(token)
        || token.startsWith('cc-'));
}"""


class BrowserError(RuntimeError):
    """A browser failure with a message suitable for an MCP client."""

    def __init__(self, message: str, *, code: str | None = None, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.outcome_unknown = outcome_unknown

    @classmethod
    def disconnected(cls, *, outcome_unknown: bool = False) -> BrowserError:
        return cls("The isolated browser was interrupted.", code="browser_disconnected", outcome_unknown=outcome_unknown)


logger = logging.getLogger(__name__)

_VERIFIED_STEPS = frozenset({"navigate", "snapshot", "click", "download"})
_DRIVER_LOG_LIMIT = 65_536


def _driver_ended_early(error: BaseException) -> bool:
    """True when the driver died before the handshake, which is worth one bounded retry."""
    text = str(error).casefold()
    return "connection closed" in text or "driver process" in text


def _driver_log_path() -> Path:
    return Path(tempfile.gettempdir()) / "gemini-computer-use" / "browser-driver.log"


@contextmanager
def _driver_stderr_log(path: Path) -> Iterator[None]:
    """Send the Playwright driver's stderr to a small capped log.

    Playwright exposes no public switch for the driver's stderr, so this reads the
    private hook its transport uses. The hook is optional: if a future release
    renames it the browser still starts and the log simply stays empty.
    """
    try:
        from playwright._impl import transport as playwright_transport

        original = playwright_transport._get_stderr_fileno
    except Exception:  # noqa: BLE001 - any import shape change just disables the log
        yield
        return
    handle = None
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _DRIVER_LOG_LIMIT:
            path.write_bytes(path.read_bytes()[-_DRIVER_LOG_LIMIT:])
        handle = path.open("ab", buffering=0)
        os.set_inheritable(handle.fileno(), True)
        playwright_transport._get_stderr_fileno = lambda: handle.fileno()
    try:
        yield
    finally:
        playwright_transport._get_stderr_fileno = original
        if handle is not None:
            with suppress(OSError):
                handle.close()


@dataclass(frozen=True, repr=False)
class BrowserTarget:
    """An element reference held internally across a local confirmation."""

    page: Any
    url: str
    action: tuple[str, ...]
    handle: Any
    href: str | None
    cdp_session: Any = None
    cdp_object_id: str | None = None
    backend_node_id: int | None = None


@dataclass(frozen=True, repr=False)
class _ElementRef:
    ref: str
    role: str
    name: str
    backend_node_id: int
    frame_id: str | None
    password: bool


@dataclass(frozen=True, repr=False)
class _SnapshotState:
    snapshot_id: str
    url: str
    epoch: int
    created: float
    refs: dict[str, _ElementRef]
    unreachable: int = 0


def _hostname(value: str) -> str:
    try:
        name = value.rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, AttributeError):
        raise BrowserError("Expected an exact DNS hostname.") from None
    labels = name.split(".")
    if (
        len(name) > 253
        or len(labels) < 2
        or labels[-1].isdigit()
        or labels[-1] in {"localhost", "local", "internal", "localdomain", "onion"}
        or not all(_HOST_LABEL.fullmatch(label) for label in labels)
    ):
        raise BrowserError("Expected an exact DNS hostname.")
    return name


def _https_url(url: str, allowed_hosts: frozenset[str]) -> str:
    if not url or len(url) > 4096 or "\\" in url or any(char.isspace() or ord(char) < 32 for char in url):
        raise BrowserError("Expected an HTTPS URL on an allowed host.")
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.port not in {None, 443}
            or parsed.username is not None
            or parsed.password is not None
            or _hostname(parsed.hostname or "") not in allowed_hosts
        ):
            raise BrowserError("Expected an HTTPS URL on an allowed host.")
    except (ValueError, BrowserError):
        raise BrowserError("Expected an HTTPS URL on an allowed host.") from None
    return url


def validate_public_browser_host(host: str) -> None:
    """Reject non-public DNS before typing into a regular Chrome window."""
    name = _hostname(host)
    if (name.endswith(".home.arpa") or name.rsplit(".", 1)[-1] in _PRIVATE_BROWSER_SUFFIXES
            or not _DNS_CHECKS.acquire(blocking=False)):
        raise BrowserError("The address must resolve only to public IPs.")
    resolved: Queue = Queue(maxsize=1)

    def lookup() -> None:
        try:
            resolved.put(socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        except OSError:
            resolved.put(())
        finally:
            _DNS_CHECKS.release()

    try:
        threading.Thread(target=lookup, name="desktop-browser-dns", daemon=True).start()
    except RuntimeError:
        _DNS_CHECKS.release()
        raise BrowserError("The public DNS check is unavailable.") from None
    try:
        addresses = resolved.get(timeout=3)
    except Empty:
        raise BrowserError("The public DNS check timed out.") from None
    ips = [_normalized_ip(address[0]) for _, _, _, _, address in addresses]
    if any(ip in _FAKE_IP_RANGE for ip in ips) and all(
        ip in _FAKE_IP_RANGE or _is_public_ip(ip) for ip in ips
    ):
        raise BrowserError(_FAKE_IP_MESSAGE, code="browser_proxy_fake_ip")
    if not ips or any(not _is_public_ip(ip) for ip in ips):
        raise BrowserError("The address must resolve only to public IPs.")


def _normalized_ip(address: str):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_public_ip(ip) -> bool:
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


_UPSTREAM_PROXY = re.compile(r"http://(\[[0-9a-f:.]+\]|[a-z0-9](?:[a-z0-9.\-]{0,251})[a-z0-9]):(\d{1,5})\Z",
                             re.IGNORECASE)


def parse_upstream_proxy(value: Any) -> tuple[str, int] | None:
    """Read the optional upstream proxy setting, rejecting anything but http://host:port."""
    if value is None or value is False or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Set browser_upstream_proxy to a value like http://127.0.0.1:8080.")
    match = _UPSTREAM_PROXY.match(value.strip())
    if match is None:
        raise ValueError("Set browser_upstream_proxy to a value like http://127.0.0.1:8080.")
    host, port = match.group(1), int(match.group(2))
    if not 0 < port < 65536:
        raise ValueError("The browser_upstream_proxy port is out of range.")
    return host, port


def _proxy_tunnel(upstream: tuple[str, int], host: str, port: int, timeout: float = 5) -> socket.socket:
    """Open a CONNECT tunnel through the configured upstream proxy.

    The upstream resolves the destination name itself, which is why the local
    fake-IP guard does not apply to this mode; the host allowlist above it still does.
    """
    try:
        tunnel = socket.create_connection(upstream, timeout=timeout)
    except OSError as error:
        raise OSError("The upstream proxy is unreachable.") from error
    request = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii")
    try:
        tunnel.settimeout(timeout)
        tunnel.sendall(request)
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = tunnel.recv(1024)
            if not chunk:
                raise OSError("The upstream proxy closed the tunnel.")
            response += chunk
            if len(response) > 8192:
                raise OSError("The upstream proxy response was too large.")
    except OSError:
        tunnel.close()
        raise
    status = response.split(b"\r\n", 1)[0].decode("latin-1", "replace").split(" ")
    if len(status) < 2 or status[1] != "200":
        tunnel.close()
        raise OSError("The upstream proxy refused the tunnel.")
    tunnel.settimeout(5)
    return tunnel


def _public_connection(host: str, timeout: float = 5) -> socket.socket:

    deadline = time.monotonic() + min(5, timeout)
    targets = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    fake_ip = False
    for family, sock_type, protocol, _, address in targets:
        ip = _normalized_ip(address[0])
        fake_ip = fake_ip or ip in _FAKE_IP_RANGE
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        upstream = socket.socket(family, sock_type, protocol)
        try:
            upstream.settimeout(remaining)
            upstream.connect(address)
        except OSError:
            upstream.close()
            continue
        upstream.settimeout(5)
        return upstream
    if fake_ip:
        raise OSError(_FAKE_IP_MESSAGE)
    raise OSError("No reachable public address.")

class _ConnectHandler(BaseHTTPRequestHandler):
    timeout = 5
    protocol_version = "HTTP/1.1"
    server: _ConnectProxy

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_CONNECT(self) -> None:
        self.close_connection = True
        host, _, port = self.path.rpartition(":")
        try:
            name = _hostname(host)
        except BrowserError:
            self.send_error(403)
            return
        if port != "443" or name not in self.server.allowed_hosts:
            self.send_error(403)
            return
        try:
            if self.server.upstream is not None:
                upstream = _proxy_tunnel(self.server.upstream, name, 443)
            else:
                upstream = _public_connection(name)
        except OSError:
            self.send_error(502)
            return

        with upstream:
            self.connection.settimeout(5)
            try:
                self.send_response_only(200, "Connection established")
                self.end_headers()
                clients = {self.connection: upstream, upstream: self.connection}
                while not self.server.stopping.is_set():
                    readable, _, _ = select.select(list(clients), [], [], 0.5)
                    for source in readable:
                        data = source.recv(65536)
                        if not data:
                            return
                        clients[source].sendall(data)
            except OSError:
                return


class _ConnectProxy(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, allowed_hosts: frozenset[str], upstream: tuple[str, int] | None = None) -> None:
        self.allowed_hosts = allowed_hosts
        self.upstream = upstream
        self.stopping = threading.Event()
        self._slots = threading.BoundedSemaphore(24)
        super().__init__(("127.0.0.1", 0), _ConnectHandler)
        self._worker = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="isolated-browser-proxy",
            daemon=True,
        )
        self._worker.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        pass

    def close(self) -> None:
        self.stopping.set()
        self.shutdown()
        self.server_close()
        self._worker.join()


class _DownloadConnection(HTTPSConnection):
    def __init__(self, host: str, timeout: float, upstream: tuple[str, int] | None = None) -> None:
        self._tls = ssl.create_default_context()
        self._upstream = upstream
        super().__init__(host, port=443, timeout=timeout, context=self._tls)

    def connect(self) -> None:
        deadline = time.monotonic() + self.timeout
        raw = (_proxy_tunnel(self._upstream, self.host, 443, self.timeout)
               if self._upstream is not None else _public_connection(self.host, self.timeout))
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            raw.settimeout(remaining)
            self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)
        except OSError:
            raw.close()
            raise


@contextmanager
def _close_at_deadline(connection: socket.socket, delay: float) -> Iterator[None]:
    def interrupt() -> None:
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(delay, interrupt)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


_BLOCKED_DOWNLOAD_EXTENSIONS = frozenset({".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".scr", ".dll"})


def _download_suffix(name: str) -> str:
    leaf = unquote(name).replace("\\", "/").rsplit("/", 1)[-1].split(":", 1)[0].rstrip(" .")
    suffix = Path(leaf).suffix.casefold()
    if suffix in _BLOCKED_DOWNLOAD_EXTENSIONS:
        raise BrowserError("Executable or script downloads are blocked by the browser policy.")
    return suffix


def _save_download(
    response: HTTPResponse, root: Path, source_path: str, deadline: float, *,
    check=None, verify_directory=None,
) -> dict[str, str | int]:
    if response.length is not None and response.length > _DOWNLOAD_LIMIT:
        raise BrowserError("The file exceeds the 25 MiB download limit.")
    suffix = _download_suffix(source_path)
    if disposition := response.getheader("Content-Disposition"):
        header = Message()
        header["Content-Disposition"] = disposition
        for key, value in header.get_params(header="Content-Disposition", failobj=()):
            if key.casefold() == "filename":
                _download_suffix(collapse_rfc2231_value(value))
    if suffix not in _FILE_SUFFIXES:
        suffix = ".download"
    temporary: Path | None = None
    size = 0
    def still_authorized():
        if time.monotonic() >= deadline:
            raise BrowserError("The download timed out.")
        if check is not None:
            check()

    try:
        still_authorized()
        if verify_directory is not None:
            verify_directory()
        with tempfile.NamedTemporaryFile(dir=root, prefix="file-", suffix=".part", delete=False) as staging:
            temporary = Path(staging.name)
            if verify_directory is not None:
                import msvcrt

                from .local_tools import _verify_opened_path

                _verify_opened_path(msvcrt.get_osfhandle(staging.fileno()), temporary.absolute())
            while True:
                still_authorized()
                chunk = response.read1(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > _DOWNLOAD_LIMIT:
                    raise BrowserError("The file exceeds the 25 MiB download limit.")
                staging.write(chunk)
        still_authorized()
        expected = response.getheader("Content-Length")
        if expected is not None and expected.isdecimal() and size != int(expected):
            raise BrowserError("The file transfer ended early.")
        destination = temporary.with_suffix(suffix)
        if verify_directory is not None:
            verify_directory()
        still_authorized()
        temporary.rename(destination)
        return {"filename": destination.name, "bytes": size}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class IsolatedBrowser:
    """Own a dedicated browser. Call all public methods from one worker thread."""

    HANDOFF_TIMEOUT_SECONDS = 300

    def __init__(
        self,
        allowed_hosts: Iterable[str],
        download_root: Path | None = None,
        *,
        timeout_ms: int = 10_000,
        headless: bool = False,
        channel: Literal["chrome", "msedge"] | None = None,
        download_boundary: Path | None = None,
        upstream_proxy: str | tuple[str, int] | None = None,
    ) -> None:
        if channel not in (None, "chrome", "msedge"):
            raise ValueError("The isolated browser channel must be chrome or msedge.")
        self.allowed_hosts = frozenset(_hostname(host) for host in allowed_hosts)
        self.upstream_proxy = (parse_upstream_proxy(upstream_proxy)
                               if isinstance(upstream_proxy, str) or upstream_proxy is None
                               else upstream_proxy)
        self.download_root = download_root
        self.download_boundary = download_boundary
        self.timeout_ms = max(1000, min(30_000, timeout_ms))
        self.default_headless = headless
        self._session_headless: bool | None = None
        self.channel = channel
        self._proxy: _ConnectProxy | None = None
        self._playwright: Any | None = None
        self._driver_pid: int | None = None
        self._playwright_error: type[Exception] = RuntimeError
        self._playwright_timeout: type[Exception] = TimeoutError
        self._browser: Any | None = None
        self._context: Any | None = None
        self._page: Any | None = None
        self._verified_steps: set[str] = set()
        self._console_errors: deque[dict] = deque(maxlen=12)
        self._pending: set[Any] = set()
        self._network_overflow = False
        self._network_changed = 0.0
        self._interrupted = False
        self._page_epoch = 0
        self._snapshots: dict[str, _SnapshotState] = {}
        self._watchdog_sequence = 0
        self._watchdog_events: deque[tuple[int, dict]] = deque(maxlen=12)
        self._watchdog_failed = False
        self._handoff: dict[str, Any] | None = None
        self.verified = False

    @property
    def running(self) -> bool:
        return bool(not self._interrupted and self._context and self._page and not self._page.is_closed())

    @property
    def headless(self) -> bool:
        return self.default_headless if self._session_headless is None else self._session_headless

    def _interrupt(self, page: Any, reason: str) -> None:
        if self._page is page and not self._interrupted:
            self._interrupted = True
            logger.warning("Isolated Chromium interrupted (%s)", reason)

    def _operation_error(self, error: Exception, message: str, *, action_started: bool = False) -> BrowserError:
        detail = str(error).casefold()
        if "connection closed" in detail or "driver process" in detail:
            self._interrupt(self._page, "driver-disconnected")
        elif "target crashed" in detail or "page crashed" in detail:
            self._interrupt(self._page, "renderer-crashed")
        elif "target page, context or browser has been closed" in detail:
            self._interrupt(self._page, "target-closed")
        if not self.running:
            return BrowserError.disconnected(outcome_unknown=action_started)
        return BrowserError(message)

    DRIVER_ATTEMPTS = 2
    DRIVER_RETRY_SECONDS = 0.8

    def _attach_driver(self, factory: Any) -> tuple[Any, Any]:
        """Start the Playwright driver, retrying once if it dies before the handshake.

        A driver that fails during attach leaves no page and no side effect behind, so
        one bounded retry is safe. Without it a silent driver exit surfaced as an untyped
        MCP failure with nothing to diagnose, which is why the stderr log exists too.
        Each attempt gets a fresh driver object because a failed one is unusable.
        """
        problem: Exception | None = None
        for attempt in range(1, self.DRIVER_ATTEMPTS + 1):
            driver = factory()
            try:
                with _driver_stderr_log(_driver_log_path()):
                    return driver, driver.start()
            except Exception as error:  # noqa: BLE001 - only early exits are retried
                problem = error
                if not _driver_ended_early(error):
                    raise
                logger.warning("playwright driver exited during attach (attempt %s)", attempt)
                if attempt < self.DRIVER_ATTEMPTS:
                    time.sleep(self.DRIVER_RETRY_SECONDS)
        raise BrowserError(
            "The isolated browser driver could not be started.",
            code="driver_unavailable",
        ) from problem

    def start(self, profile: Path | None = None, *, headless: bool | None = None) -> dict[str, str]:
        if self.running:
            return {"state": "ready"}
        if not self.allowed_hosts:
            raise BrowserError("The local browser host allowlist is empty.")
        self.close()
        self._interrupted = False
        self.verified = False
        try:
            from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout, sync_playwright
        except ImportError:
            raise BrowserError("Install the optional Playwright browser requirements first.") from None

        self._playwright_error = Error
        self._playwright_timeout = PlaywrightTimeout
        stage = "local proxy"
        try:
            self._proxy = _ConnectProxy(self.allowed_hosts, self.upstream_proxy)
            stage = "Playwright driver"
            driver, self._playwright = self._attach_driver(sync_playwright)
            # Read the pinned Playwright subprocess seam before Chromium creates children.
            process = getattr(getattr(getattr(driver, "_client", None), "_transport", None), "_proc", None)
            self._driver_pid = getattr(process, "pid", None)
            if current_job.get() is not None:
                if process is None:
                    raise RuntimeError("The Playwright driver could not be attached to the worker job.")
                guard_worker(process)
            launch_options = dict(
                headless=self.default_headless if headless is None else headless,
                channel=self.channel,
                chromium_sandbox=True,
                proxy={"server": self._proxy.url, "bypass": "<-loopback>"},
                args=[
                    "--disable-background-networking",
                    "--disable-http2",
                    "--disable-quic",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                ],
                timeout=self.timeout_ms,
            )
            context_options = dict(
                accept_downloads=False,
                service_workers="block",
                viewport={"width": 1280, "height": 800},
            )
            if profile is None:
                stage = "sandboxed Chromium launch"
                self._browser = self._playwright.chromium.launch(**launch_options)
                stage = "isolated browser context"
                self._context = self._browser.new_context(**context_options)
            else:
                stage = "sandboxed Chromium profile launch"
                self._context = self._playwright.chromium.launch_persistent_context(
                    profile, **launch_options, **context_options,
                )
            self._context.set_default_timeout(self.timeout_ms)
            self._context.set_default_navigation_timeout(self.timeout_ms)
            stage = "first sandboxed page"
            self._page = self._context.new_page()
            self._page.on("console", self._record_console)
            self._page.on("pageerror", lambda _error: self._console_errors.append({"type": "pageerror"}))
            self._page.on("request", self._request_started)
            self._page.on("requestfinished", self._request_ended)
            self._page.on("requestfailed", self._request_ended)
            self._page.on("framenavigated", self._frame_navigated)
            page = self._page
            page.on("crash", lambda _page: self._interrupt(page, "renderer-crashed"))
            page.on("close", lambda _page: self._interrupt(page, "target-closed"))
            page.on("dialog", lambda dialog: self._dismiss_dialog(page, dialog))
            page.on("download", lambda download: self._deny_page_download(page, download))
            page.on("popup", lambda popup: self._close_popup(page, popup))
            for page in self._context.pages:
                if page != self._page:
                    page.close()
            self._session_headless = headless
        except BrowserError:
            # A specific code is more useful than the generic start message, so keep it.
            self.close()
            raise
        except (Error, OSError, RuntimeError) as error:
            self.close()
            channel = self.channel or "bundled"
            if stage == "first sandboxed page" and isinstance(error, Error) and "Target crashed" in str(error):
                advice = " Try a locally installed sandboxed browser_channel such as chrome or msedge." if not self.channel else ""
                raise BrowserError(f"The isolated browser renderer crashed ({channel}).{advice}") from None
            raise BrowserError(f"Could not start the isolated browser during {stage} ({channel}).") from None
        return {"state": "ready"}

    def _active_page(self, *, allow_blank: bool = False) -> Any:
        self._gate_handoff()
        if not self.running:
            raise BrowserError("Start the isolated browser first.")
        if not (allow_blank and self._page.url == "about:blank"):
            _https_url(self._page.url, self.allowed_hosts)
        return self._page

    def _gate_handoff(self) -> None:
        """Refuse scripted work while a human has taken over the visible session."""
        if self._handoff is None:
            return
        if time.monotonic() - self._handoff["since"] > self.HANDOFF_TIMEOUT_SECONDS:
            self._handoff = None
            return
        raise BrowserError(
            "The isolated browser is paused for human takeover. Resume it before acting.",
            code="handoff_active",
        )

    def begin_handoff(self, reason: str) -> dict[str, Any]:
        page = self._active_page(allow_blank=True)
        location = self._location(page)
        with suppress(Exception):
            page.bring_to_front()
        self._handoff = {"since": time.monotonic(), "reason": reason, "url": location["url"]}
        return {
            "status": "waiting_for_user", "reason": reason, "url": location["url"],
            "timeout_ms": self.HANDOFF_TIMEOUT_SECONDS * 1000,
            "note": "Finish the manual step in the isolated window, then call this tool with resume=true.",
        }

    def finish_handoff(self) -> dict[str, Any]:
        if not self.handoff_pending:
            raise BrowserError("No human takeover is pending for this session.", code="handoff_not_pending")
        if not self.running:
            raise BrowserError.disconnected()
        self._location(self._page)
        waited = int((time.monotonic() - self._handoff["since"]) * 1000)
        self._handoff = None
        return {"status": "resumed", "waited_ms": waited}

    @property
    def handoff_pending(self) -> bool:
        if self._handoff is not None and time.monotonic() - self._handoff["since"] > self.HANDOFF_TIMEOUT_SECONDS:
            self._handoff = None
        return self._handoff is not None

    def _location(self, page: Any) -> dict[str, str]:
        if page.url == "about:blank":
            return {"url": "about:blank"}
        parsed = urlsplit(_https_url(page.url, self.allowed_hosts))
        return {"url": urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))}

    def navigate(self, url: str) -> dict[str, str]:
        self._gate_handoff()
        self.validate_navigation(url)
        try:
            response = self._page.goto(url, wait_until="domcontentloaded")
        except self._playwright_error as error:
            if "net::ERR_SSL_CLIENT_AUTH_CERT_NEEDED" in str(error):
                raise BrowserError("The site requires a client certificate.", code="browser_client_certificate_required") from None
            failure = self._operation_error(error, "Navigation failed or a destination was blocked by the browser policy.",
                                            action_started=True)
            if failure.code:
                raise failure from None
            # Chromium can commit its error page just after goto reports a failed request.
            # Give that navigation time to settle before accepting another request.
            try:
                self._page.wait_for_url("chrome-error://chromewebdata/", wait_until="commit", timeout=1000)
            except self._playwright_error:
                pass
            raise failure from None
        result = self._location(self._page)
        if response is not None:
            status = response.status
            headers = getattr(response, "headers", {})
            if headers.get("cf-mitigated", "").casefold() == "challenge":
                raise BrowserError("The site requires human verification.", code="browser_human_verification_required")
            if status == 401 and headers.get("www-authenticate"):
                raise BrowserError("The site requires interactive sign-in.", code="browser_interactive_sign_in_required")
            if status >= 400:
                code = f"browser_http_{status}" if 400 <= status <= 599 else "browser_http_error"
                raise BrowserError(f"The destination returned HTTP {status}.", code=code)
            path = urlsplit(result["url"]).path
            if re.search(r"(?:^|/)(?:login|signin|sign-in|sso)(?:/|$)", path, re.IGNORECASE):
                with suppress(self._playwright_error):
                    if self._page.locator('input[type="password"]:visible').count():
                        raise BrowserError("The page requires interactive sign-in.",
                                           code="browser_interactive_sign_in_required")
        self._verified_steps.add("navigate")
        return result

    def validate_navigation(self, url: str) -> None:
        _https_url(url, self.allowed_hosts)
        if not self.running:
            raise BrowserError("Start the isolated browser first.")

    def _record_console(self, message: Any) -> None:
        if message.type != "error":
            return
        from .clipboard import _redact

        text = message.text[:600]
        text = re.sub(r"https?://[^\s]+", "[url]", text)
        text = re.sub(r"\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`", "[value]", text)
        self._console_errors.append({"type": "error", "text": _redact(" ".join(text.split()))["text"][:240]})

    def _frame_navigated(self, frame: Any) -> None:
        if self._page is not None and frame == self._page.main_frame:
            self._console_errors.clear()
            self._page_epoch += 1
            # Every short reference is bound to the page it described.
            self._snapshots.clear()

    def _watchdog_record(self, event: dict) -> None:
        self._watchdog_sequence += 1
        self._watchdog_events.append((self._watchdog_sequence, event))

    def _dismiss_dialog(self, page, dialog) -> None:
        if page is not self._page:
            return
        kind = dialog.type
        if kind not in {"alert", "confirm", "prompt", "beforeunload"}:
            kind = "other"
        try:
            dialog.dismiss()
        except (self._playwright_error, RuntimeError):
            self._watchdog_failed = True
            self._interrupt(page, "dialog-dismiss-failed")
            return
        self._watchdog_record({"event": "dialog", "kind": kind, "status": "dismissed"})

    def _deny_page_download(self, page, download) -> None:
        if page is not self._page:
            return
        try:
            download.cancel()
        except (self._playwright_error, RuntimeError):
            self._watchdog_failed = True
            self._interrupt(page, "download-cancel-failed")
            return
        self._watchdog_record({"event": "download", "status": "blocked"})

    def _close_popup(self, page, popup) -> None:
        if page is not self._page:
            return
        try:
            popup.close(run_before_unload=False)
        except (self._playwright_error, RuntimeError):
            self._watchdog_failed = True
            self._interrupt(page, "popup-close-failed")

    def watchdog_mark(self) -> int:
        return self._watchdog_sequence

    def watchdog_result(self, mark: int, *, action_started: bool = False) -> list[dict]:
        if self._watchdog_failed:
            self.close()
            raise BrowserError.disconnected(outcome_unknown=action_started)
        return [event for sequence, event in self._watchdog_events if sequence > mark]

    def _request_started(self, request: Any) -> None:
        if len(self._pending) < 256:
            self._pending.add(request)
        else:
            self._network_overflow = True
        self._network_changed = time.monotonic()

    def _request_ended(self, request: Any) -> None:
        self._pending.discard(request)
        self._network_changed = time.monotonic()

    def _wait_idle(self, page: Any, timeout_ms: int, check=None) -> bool:
        start = time.monotonic()
        deadline = start + timeout_ms / 1000
        while True:
            if check is not None:
                check()
            now = time.monotonic()
            if not self._network_overflow and not self._pending and now - max(start, self._network_changed) >= 0.5:
                return True
            if now >= deadline:
                return False
            page.wait_for_timeout(min(50, max(1, round((deadline - now) * 1000))))

    def _cdp_session(self, page: Any) -> Any:
        session = self._context.new_cdp_session(page)
        session.send("DOM.enable")
        session.send("DOM.getDocument", {"pierce": True})
        return session

    @staticmethod
    def _node_attributes(session: Any, backend_node_id: int) -> dict[str, str]:
        try:
            object_id = session.send("DOM.resolveNode", {"backendNodeId": backend_node_id})["object"]["objectId"]
            node_id = session.send("DOM.requestNode", {"objectId": object_id})["nodeId"]
            values = session.send("DOM.getAttributes", {"nodeId": node_id})["attributes"]
            return dict(zip(values[::2], values[1::2]))
        except Exception:
            return {}

    @staticmethod
    def _is_password(attributes: dict[str, str]) -> bool:
        if (attributes.get("type") or "").strip().casefold() == "password":
            return True
        tokens = (attributes.get("autocomplete") or "").strip().casefold().split()
        return any(token in _PASSWORD_AUTOCOMPLETE or token.startswith("cc-") for token in tokens)

    def _build_snapshot(self, page: Any) -> _SnapshotState:
        """Build a compact, CDP-only element table without evaluating page JavaScript."""
        session = self._cdp_session(page)
        try:
            session.send("Accessibility.enable")
            tree = session.send("Accessibility.getFullAXTree")
            try:
                main_frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
            except Exception:
                main_frame = None
            candidates: list[tuple[int, _ElementRef]] = []
            unreachable = 0
            for node in tree.get("nodes", ()):
                if node.get("ignored"):
                    continue
                role = (node.get("role") or {}).get("value") or ""
                if role not in _SNAPSHOT_ROLES:
                    continue
                name = " ".join(((node.get("name") or {}).get("value") or "").split())
                if not name or len(name) > 200:
                    continue
                backend = node.get("backendDOMNodeId")
                if not isinstance(backend, int) or backend <= 0:
                    unreachable += 1
                    continue
                frame = node.get("frameId")
                if frame and main_frame and frame != main_frame:
                    # Cross-origin OOPIF nodes are not addressable from this
                    # session. Skip rather than risk resolving the wrong node.
                    try:
                        session.send("DOM.resolveNode", {"backendNodeId": backend})
                    except Exception:
                        unreachable += 1
                        continue
                editable = role in {"textbox", "searchbox", "combobox", "spinbutton"}
                password = editable and self._is_password(self._node_attributes(session, backend))
                item = _ElementRef("", role, name, backend, frame, password)
                priority = 0 if role in _ACTION_ROLES or editable else 1
                candidates.append((priority, item))
            candidates.sort(key=lambda pair: pair[0])
            refs: dict[str, _ElementRef] = {}
            for index, (_, item) in enumerate(candidates[:_REF_LIMIT], 1):
                ref = f"e{index}"
                refs[ref] = _ElementRef(ref, item.role, item.name, item.backend_node_id,
                                        item.frame_id, item.password)
            state = _SnapshotState(secrets.token_urlsafe(12), self._location(page)["url"],
                                   self._page_epoch, time.monotonic(), refs, unreachable)
            self._snapshots[state.snapshot_id] = state
            deadline = time.monotonic() - _SNAPSHOT_TTL
            for key, previous in tuple(self._snapshots.items()):
                if previous.created < deadline:
                    self._snapshots.pop(key, None)
            return state
        finally:
            session.detach()

    def text_matches(self, text: str, appear: bool, timeout_ms: int, *, check=None) -> bool:
        if check is not None:
            check()
        page = self._active_page()
        try:
            page.get_by_text(text, exact=False).first.wait_for(
                state="attached" if appear else "detached", timeout=timeout_ms,
            )
        except self._playwright_timeout:
            return False
        except self._playwright_error as error:
            raise self._operation_error(error, "Could not inspect text on the current page.") from None
        return True

    def snapshot(
        self, include_console_errors: bool = False, network_idle_timeout_ms: int | None = None, *, check=None,
        selector: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        page = self._active_page(allow_blank=True)
        try:
            quiet = None if network_idle_timeout_ms is None else self._wait_idle(page, network_idle_timeout_ms, check)
            self._active_page(allow_blank=True)
            if selector is not None:
                return self._snapshot_target(page, *selector, check=check)
            tree = page.locator("body").aria_snapshot(timeout=self.timeout_ms)
        except self._playwright_error as error:
            raise self._operation_error(error, "Could not inspect the current page.") from None
        lines: list[str] = []
        field_indent: int | None = None
        for line in tree[:40_000].splitlines():
            indent = len(line) - len(line.lstrip())
            if field_indent is not None and indent > field_indent:
                continue
            field = _FORM_FIELD.match(line)
            if field is None:
                field_indent = None
                lines.append(line)
                continue
            field_indent = indent
            label = f" {field[3]}" if field[3] else ""
            lines.append(f"{field[1]}- {field[2]}{label}")
        result = self._location(page)
        if result["url"] != "about:blank":
            self._verified_steps.add("snapshot")
        from .clipboard import _redact

        result["accessibility_tree"] = _redact("\n".join(lines))["text"][:12_000]
        try:
            state = self._build_snapshot(page)
        except (self._playwright_error, BrowserError, OSError):
            state = None
        result["snapshot_id"] = state.snapshot_id if state else None
        result["elements"] = [
            {"element_ref": ref, "role": item.role, "name": item.name,
             **({"password": True} if item.password else {})}
            for ref, item in state.refs.items()
        ] if state else []
        result["unreachable_elements"] = state.unreachable if state else 0
        if quiet is not None:
            result["network_idle"] = quiet
        if include_console_errors:
            result["console_errors"] = list(self._console_errors)
        return result

    def _snapshot_target(self, page, role: str, name: str, *, check=None) -> dict:
        from .clipboard import _redact

        if role not in SNAPSHOT_TEXT_ROLES:
            raise BrowserError("Choose a supported text role.", code="browser_invalid_selector")
        self._active_page()
        epoch = self._page_epoch
        locator = page.get_by_role(role, name=name, exact=True)
        count = locator.count()
        if count != 1:
            raise BrowserError("The text selector must match exactly one target.",
                               code="browser_target_ambiguous" if count else "browser_target_missing")
        target = locator.element_handle(timeout=min(1000, self.timeout_ms))
        if target is None:
            raise BrowserError("The browser target disappeared.", code="browser_target_changed")
        try:
            extracted = target.evaluate(_PUBLIC_NODE_TEXT)
            if check is not None:
                check()
            if self._active_page() is not page or self._page_epoch != epoch:
                raise BrowserError("The browser target changed during inspection.", code="browser_target_changed")
            if not target.evaluate("element => element.isConnected && element.ownerDocument === document"):
                raise BrowserError("The browser target changed during inspection.", code="browser_target_changed")
            if extracted["status"] != "ok":
                code = "browser_target_protected" if extracted["status"] == "protected" else "browser_target_not_visible"
                raise BrowserError("The target is protected or not visible.", code=code)
            text = _redact(" ".join(extracted["text"].split()))["text"]
            encoded = text.encode("utf-8", errors="replace")
            self._verified_steps.add("snapshot")
            return {"text": encoded[:256].decode("utf-8", errors="ignore"),
                    **({"truncated": True} if len(encoded) > 256 or extracted["truncated"] else {})}
        except self._playwright_error as error:
            if self._page_epoch != epoch:
                raise BrowserError("The browser target changed during inspection.", code="browser_target_changed") from error
            raise
        finally:
            try:
                target.dispose()
            except self._playwright_error:
                pass

    def delta_state(self) -> dict:
        from hashlib import sha256
        from .clipboard import _redact

        try:
            page = self._active_page(allow_blank=True)
            result = {"title": _redact(page.title())["text"][:240]}
            result["focus"] = page.evaluate("""() => {
                let el = document.activeElement;
                if (!el || el.matches('input[type=password]')) return null;
                const tag = el.tagName.toLowerCase();
                const path = [];
                while (el.parentElement && path.length < 10) {
                    path.push(Array.prototype.indexOf.call(el.parentElement.children, el));
                    el = el.parentElement;
                }
                return {tag, path};
            }""")
            result["frame"] = sha256(self.screenshot()).digest()
            return result
        except (BrowserError, self._playwright_error):
            return {}

    def screenshot(self) -> bytes:
        page = self._active_page(allow_blank=True)
        try:
            return page.screenshot(
                type="png", timeout=self.timeout_ms,
                mask=[frame.locator(_FORM_ENTRY) for frame in page.frames],
            )
        except self._playwright_error as error:
            raise self._operation_error(error, "Could not capture the isolated page.") from None

    def scroll(self, delta_y: int) -> dict[str, str | int]:
        if not -2000 <= delta_y <= 2000 or not delta_y:
            raise BrowserError("Scroll distance must be within 2,000 pixels and nonzero.")
        page = self._active_page()
        try:
            page.mouse.wheel(0, delta_y)
        except self._playwright_error as error:
            raise self._operation_error(error, "Could not scroll the isolated page.", action_started=True) from None
        return {**self._location(page), "requested_delta_y": delta_y}

    def _role(self, page: Any, role: str, name: str) -> Any:
        if role not in _ACTION_ROLES or not name.strip() or len(name) > 200:
            raise BrowserError("Expected an actionable role and a nonempty accessible name.")
        return page.get_by_role(role, name=name, exact=True)

    def _label(self, page: Any, label: str) -> Any:
        if not label.strip() or len(label) > 200:
            raise BrowserError("Expected a nonempty label.")
        return page.get_by_label(label, exact=True)

    def _bind(self, page: Any, locator: Any, action: tuple[str, ...]) -> BrowserTarget:
        handle = None
        try:
            if locator.count() != 1:
                raise BrowserError("The selector must identify one element.")
            handle = locator.element_handle(timeout=self.timeout_ms)
            if not handle or not handle.is_visible() or not handle.is_enabled():
                raise BrowserError("The element is unavailable.")
            href = handle.get_attribute("href")
            if href:
                _https_url(urljoin(page.url, href), self.allowed_hosts)
            if action[0] == "type" and handle.evaluate(_CREDENTIAL_ENTRY):
                raise BrowserError("Complete credential and payment fields in the local browser window.")
            return BrowserTarget(page, page.url, action, handle, href)
        except (self._playwright_error, BrowserError) as error:
            if handle is not None:
                self._dispose(handle)
            if isinstance(error, BrowserError):
                raise
            raise self._operation_error(error, "The element could not be prepared for confirmation.") from None

    def bind_role(self, role: str, name: str) -> BrowserTarget:
        page = self._active_page()
        return self._bind(page, self._role(page, role, name), ("click", role, name))

    def bind_label(self, label: str) -> BrowserTarget:
        page = self._active_page()
        return self._bind(page, self._label(page, label), ("type", label))

    def _resolve_snapshot(self, snapshot_id: str, page: Any) -> _SnapshotState:
        state = self._snapshots.get(snapshot_id)
        if (
            state is None or state.epoch != self._page_epoch
            or state.url != self._location(page)["url"]
            or time.monotonic() - state.created > _SNAPSHOT_TTL
        ):
            raise BrowserError("The snapshot is stale. Capture a fresh snapshot before acting.",
                               code="browser_snapshot_expired")
        return state

    def _ref_item(self, snapshot_id: str, element_ref: str, page: Any) -> tuple[_SnapshotState, _ElementRef]:
        state = self._resolve_snapshot(snapshot_id, page)
        item = state.refs.get(element_ref)
        if item is None:
            raise BrowserError("The element reference is not in this snapshot.", code="browser_target_missing")
        if item.password:
            raise BrowserError("Credential fields cannot be filled by the isolated browser.",
                               code="browser_target_protected")
        return state, item

    def bind_ref(self, snapshot_id: str, element_ref: str, action: str) -> BrowserTarget:
        if action not in {"click", "type"}:
            raise BrowserError("Unsupported reference action.", code="browser_invalid_selector")
        page = self._active_page()
        _, item = self._ref_item(snapshot_id, element_ref, page)
        session = self._cdp_session(page)
        try:
            attributes = self._node_attributes(session, item.backend_node_id)
            if self._is_password(attributes):
                raise BrowserError("Credential fields cannot be filled by the isolated browser.",
                                   code="browser_target_protected")
            href = attributes.get("href")
            if href:
                _https_url(urljoin(page.url, href), self.allowed_hosts)
            object_id = session.send("DOM.resolveNode", {"backendNodeId": item.backend_node_id})["object"]["objectId"]
            return BrowserTarget(page, page.url, (action, "ref", element_ref), None, href,
                                 session, object_id, item.backend_node_id)
        except Exception:
            session.detach()
            raise

    def _ref_position(self, session: Any, item: _ElementRef) -> tuple[float, float, dict[str, str]]:
        object_id = session.send("DOM.resolveNode", {"backendNodeId": item.backend_node_id})["object"]["objectId"]
        session.send("DOM.scrollIntoViewIfNeeded", {"objectId": object_id})
        described = session.send("DOM.describeNode", {"objectId": object_id})["node"]
        if described.get("backendNodeId") != item.backend_node_id:
            raise BrowserError("The browser target changed after confirmation was requested.",
                               code="browser_target_changed")
        attributes = self._node_attributes(session, item.backend_node_id)
        if self._is_password(attributes):
            raise BrowserError("Credential fields cannot be filled by the isolated browser.",
                               code="browser_target_protected")
        quad = session.send("DOM.getBoxModel", {"objectId": object_id})["model"]["content"]
        x = sum(quad[index] for index in (0, 2, 4, 6)) / 4
        y = sum(quad[index] for index in (1, 3, 5, 7)) / 4
        if x < 1 or y < 1:
            raise BrowserError("The selected element has no visible bounds.", code="browser_target_not_visible")
        return x, y, attributes

    def click_ref(self, snapshot_id: str, element_ref: str, *, binding: BrowserTarget | None = None) -> dict[str, str]:
        page = self._active_page()
        _, item = self._ref_item(snapshot_id, element_ref, page)
        session = binding.cdp_session if binding is not None else self._cdp_session(page)
        started = False
        try:
            if binding is not None and (
                binding.action != ("click", "ref", element_ref) or binding.page is not page
                or binding.url != page.url or binding.backend_node_id != item.backend_node_id
            ):
                raise BrowserError("The browser target changed after confirmation was requested.",
                                   code="browser_target_changed")
            x, y, attributes = self._ref_position(session, item)
            if attributes.get("href"):
                _https_url(urljoin(page.url, attributes["href"]), self.allowed_hosts)
            started = True
            session.send("Input.dispatchMouseEvent", {
                "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1,
            })
            session.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
            })
        except self._playwright_error as error:
            raise self._operation_error(error, "The isolated browser could not click the referenced element.",
                                        action_started=started) from None
        finally:
            if binding is None:
                session.detach()
        result = self._location(page)
        self._verified_steps.add("click")
        return result

    def type_ref(
        self, snapshot_id: str, element_ref: str, text: str, *, binding: BrowserTarget | None = None,
    ) -> dict[str, str | bool]:
        if not text or len(text) > 2048 or "\x00" in text:
            raise BrowserError("Expected bounded, nonempty text.")
        page = self._active_page()
        _, item = self._ref_item(snapshot_id, element_ref, page)
        if item.role not in {"textbox", "searchbox", "combobox", "spinbutton"}:
            raise BrowserError("The referenced element is not a text field.", code="browser_invalid_selector")
        session = binding.cdp_session if binding is not None else self._cdp_session(page)
        started = False
        try:
            if binding is not None and (
                binding.action != ("type", "ref", element_ref) or binding.page is not page
                or binding.url != page.url or binding.backend_node_id != item.backend_node_id
            ):
                raise BrowserError("The browser target changed after confirmation was requested.",
                                   code="browser_target_changed")
            x, y, _ = self._ref_position(session, item)
            started = True
            session.send("Input.dispatchMouseEvent", {
                "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1,
            })
            session.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
            })
            session.send("Input.insertText", {"text": text})
            verified = False
            for node in session.send("Accessibility.getFullAXTree").get("nodes", ()):
                if node.get("backendDOMNodeId") == item.backend_node_id:
                    verified = (node.get("value") or {}).get("value") == text
                    break
            self._verified_steps.add("snapshot")
            return {**self._location(page), "verified": verified}
        except self._playwright_error as error:
            raise self._operation_error(error, "The isolated browser could not fill the referenced element.",
                                        action_started=started) from None
        finally:
            if binding is None:
                session.detach()

    def ref_name(self, snapshot_id: str, element_ref: str) -> str:
        page = self._active_page()
        _, item = self._ref_item(snapshot_id, element_ref, page)
        return item.name

    def _dispose(self, handle: Any) -> None:
        try:
            handle.dispose()
        except self._playwright_error:
            pass

    def release_target(self, binding: BrowserTarget) -> None:
        if binding.handle is not None:
            self._dispose(binding.handle)
        if binding.cdp_session is not None:
            with suppress(Exception):
                binding.cdp_session.detach()

    def _resolve_target(
        self, page: Any, locator: Any, action: tuple[str, ...], binding: BrowserTarget | None,
    ) -> Any:
        if locator.count() != 1:
            raise BrowserError("The selector must identify one element.")
        if binding is None:
            return locator
        if (
            binding.action != action or binding.page is not page or binding.url != page.url
            or not locator.evaluate("(current, previous) => current === previous", binding.handle, timeout=self.timeout_ms)
            or binding.href != binding.handle.get_attribute("href")
        ):
            raise BrowserError("The browser target changed after confirmation was requested.")
        return binding.handle

    def click_role(self, role: str, name: str, *, binding: BrowserTarget | None = None) -> dict[str, str]:
        page = self._active_page()
        locator = self._role(page, role, name)
        started = False
        try:
            target = self._resolve_target(page, locator, ("click", role, name), binding)
            reference = target.get_attribute("href")
            if reference:
                _https_url(urljoin(page.url, reference), self.allowed_hosts)
            started = True
            target.click(timeout=self.timeout_ms)
        except self._playwright_error as error:
            raise self._operation_error(error, "The isolated browser could not click the specified element.",
                                        action_started=started) from None
        result = self._location(page)
        self._verified_steps.add("click")
        return result

    def type_label(
        self, label: str, text: str, *, binding: BrowserTarget | None = None,
    ) -> dict[str, str | bool]:
        if len(text) > 2048 or "\x00" in text:
            raise BrowserError("Expected a nonempty label and at most 2,048 characters of text.")
        page = self._active_page()
        locator = self._label(page, label)
        started = False
        try:
            target = self._resolve_target(page, locator, ("type", label), binding)
            if locator.evaluate(_CREDENTIAL_ENTRY, timeout=self.timeout_ms):
                raise BrowserError("Complete credential and payment fields in the local browser window.")
            started = True
            target.fill(text, timeout=self.timeout_ms)
            verified = locator.evaluate(
                "element => element.isContentEditable ? element.textContent : element.value",
                timeout=self.timeout_ms,
            ) == text
        except self._playwright_error as error:
            raise self._operation_error(error, "The isolated browser could not fill the specified element.",
                                        action_started=started) from None
        return {**self._location(page), "verified": verified}

    def download(self, url: str, *, check=None) -> dict[str, str | int]:
        """Save an approved HTTPS file without using browser session cookies."""

        self.validate_download(url)
        deadline = time.monotonic() + self.timeout_ms / 1000
        try:
            root = self._download_directory()
            def verify_directory():
                if self._download_directory() != root:
                    raise BrowserError("The download directory changed.")

            for _ in range(6):
                if check is not None:
                    check()
                parsed = urlsplit(_https_url(url, self.allowed_hosts))
                _download_suffix(parsed.path)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BrowserError("The download timed out.")
                connection = _DownloadConnection(_hostname(parsed.hostname or ""), remaining, self.upstream_proxy)
                with closing(connection):
                    connection.connect()
                    live_socket = connection.sock
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or live_socket is None:
                        raise BrowserError("The download timed out.")
                    with _close_at_deadline(live_socket, remaining):
                        target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
                        if parsed.query:
                            target += "?" + quote(parsed.query, safe="%:/?@!$&'()*+,;=-._~")
                        connection.request("GET", target, headers={"Accept-Encoding": "identity"})
                        with connection.getresponse() as response:
                            location = response.getheader("Location")
                            if response.status in _REDIRECTS and location:
                                url = urljoin(url, location)
                                continue
                            if response.status != 200:
                                raise BrowserError(f"The file destination returned HTTP {response.status}.")
                            result = _save_download(response, root, parsed.path, deadline, check=check,
                                                    verify_directory=verify_directory)
                            self._verified_steps.add("download")
                            return result
        except (HTTPException, OSError) as error:
            if time.monotonic() >= deadline or isinstance(error, TimeoutError):
                raise BrowserError("The download timed out.") from None
            raise BrowserError("Could not download the approved file securely.") from None
        raise BrowserError("The download exceeded the redirect limit.")

    def validate_download(self, url: str) -> None:
        safe_url = _https_url(url, self.allowed_hosts)
        _download_suffix(urlsplit(safe_url).path)
        self._active_page(allow_blank=True)
        self._download_directory()

    def _download_directory(self) -> Path:
        if self.download_root is None:
            raise BrowserError("Configure a local browser download directory first.")
        try:
            root = self.download_root.resolve(strict=True)
            if self.download_boundary is not None:
                boundary = self.download_boundary.absolute()
                if (boundary.resolve(strict=True) != boundary or root != self.download_root.absolute()
                        or not root.is_relative_to(boundary)):
                    raise BrowserError("Download storage must be inside the V2 downloads directory without redirection.")
            if not root.is_dir():
                raise BrowserError("The local download directory is unavailable.")
            return root
        except BrowserError:
            raise
        except (OSError, RuntimeError):
            raise BrowserError("The local download directory is unavailable.") from None

    def close(self) -> dict[str, str]:
        context, browser, playwright, proxy = self._context, self._browser, self._playwright, self._proxy
        self._page = self._context = self._browser = self._playwright = self._proxy = None
        self._driver_pid = None
        self._session_headless = None
        self._snapshots.clear()
        self._console_errors.clear()
        self._pending.clear()
        self._network_overflow = False
        self._network_changed = 0.0
        self._watchdog_events.clear()
        self._watchdog_failed = False
        clean = True
        try:
            for resource in (context, browser):
                if resource is not None:
                    try:
                        resource.close()
                    except (self._playwright_error, RuntimeError):
                        clean = False
            if playwright is not None:
                playwright.stop()
        except (self._playwright_error, RuntimeError):
            clean = False
        finally:
            if proxy is not None:
                proxy.close()
        if context is not None:
            self.verified = clean and _VERIFIED_STEPS <= self._verified_steps
        self._verified_steps.clear()
        return {"state": "closed"}
