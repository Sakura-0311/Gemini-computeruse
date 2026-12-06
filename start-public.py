"""Start a local MCP mode and its pinned V2 SSH tunnel."""

import argparse
import base64
from collections.abc import Callable
from contextlib import contextmanager, suppress
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, getproxies


APP_DIRECTORY = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIRECTORY / "src"))
from gemini_computer_use.endpoint import ENDPOINT


FORWARD = ENDPOINT.forward
LOOPBACK = ENDPOINT.loopback
TUNNEL_MUTEX = r"Local\GeminiComputerUseV2Tunnel"
_CONTROL_ACTIVITY = {"idle", "active", "pausing", "paused", "emergency"}
_CONTROL_TARGET = re.compile(r"[a-z0-9][a-z0-9._ -]{0,59}\.exe", re.ASCII)
_GUI_OUTPUT_LOCK = threading.Lock()


class LauncherError(RuntimeError):
    def __init__(self, message: str, reason: str = "start-failed") -> None:
        super().__init__(message)
        self.reason = reason


def report(gui: bool, state: str, reason: str = "") -> None:
    if gui:
        with _GUI_OUTPUT_LOCK, suppress(OSError, ValueError):
            print(f"MCP_GUI\t{state}\t{reason}", flush=True)


def watch_gui_input(stop: threading.Event, backend: Callable[[], subprocess.Popen | None]) -> None:
    try:
        for line in sys.stdin:
            command = line.rstrip("\r\n")
            if command == "STOP":
                break
            if command in {"PAUSE", "RESUME"}:
                process = backend()
                if process and process.stdin is not None:
                    with suppress(OSError, ValueError):
                        process.stdin.write(command + "\n")
                        process.stdin.flush()
    except (OSError, ValueError):
        pass
    finally:
        stop.set()


def observe_backend_activity(backend: subprocess.Popen) -> None:
    if backend.stdout is None:
        return
    with backend.stdout:
        for line in backend.stdout:
            prefix, _, remainder = line.rstrip("\r\n").partition("\t")
            activity, _, target = remainder.partition("\t")
            if prefix != "MCP_CONTROL" or activity not in _CONTROL_ACTIVITY:
                continue
            report(True, "control-activity", activity)
            target = target if activity in {"active", "pausing"} and _CONTROL_TARGET.fullmatch(target) else ""
            report(True, "control-target", target)


class JobLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_int64), ("job_time", ct.c_int64), ("flags", wt.DWORD),
        ("minimum_working_set", ct.c_size_t), ("maximum_working_set", ct.c_size_t),
        ("active_limit", wt.DWORD), ("affinity", ct.c_size_t), ("priority", wt.DWORD),
        ("scheduling_class", wt.DWORD),
    ]


class JobInformation(ct.Structure):
    _fields_ = [
        ("limits", JobLimits), ("io", ct.c_uint64 * 6),
        ("process_memory", ct.c_size_t), ("job_memory", ct.c_size_t),
        ("peak_process_memory", ct.c_size_t), ("peak_job_memory", ct.c_size_t),
    ]


@dataclass(frozen=True)
class Gateway:
    host: str
    port: int
    origin: str
    account: str
    identity: Path
    known_hosts: Path


def valid_host(value: str) -> bool:
    return (
        len(value) <= 253
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label, re.I | re.ASCII)
                for label in value.split("."))
    )


def load_gateway(state_dir: Path) -> Gateway:
    try:
        settings = json.loads((state_dir / "gateway.json").read_text(encoding="utf-8-sig"))
        host, port = settings["host"], settings["port"]
        origin, account = settings["origin"], settings["account"]
        fingerprint = settings["fingerprint"]
        if not isinstance(host, str) or not valid_host(host) or type(port) is not int or not 1 <= port <= 65535:
            raise LauncherError("gateway.json requires a valid SSH host and port.")
        if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", account):
            raise LauncherError("gateway.json requires a valid SSH account name.")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint):
            raise LauncherError("gateway.json requires a pinned ED25519 SHA-256 fingerprint.")
        if not isinstance(origin, str) or not origin.isascii() or any(char.isspace() for char in origin):
            raise LauncherError("gateway.json requires an exact HTTPS origin.")
        parsed_origin = urlsplit(origin)
        if (
            parsed_origin.scheme != "https" or not parsed_origin.hostname or not valid_host(parsed_origin.hostname)
            or parsed_origin.username is not None or parsed_origin.path not in ("", "/")
            or parsed_origin.query or parsed_origin.fragment or "?" in origin or "#" in origin
            or (parsed_origin.port is not None and not 1 <= parsed_origin.port <= 65535)
        ):
            raise LauncherError("gateway.json requires an exact HTTPS origin.")
    except FileNotFoundError as exc:
        raise LauncherError("Missing .state/ssh-v2/gateway.json.") from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise LauncherError("gateway.json is invalid.") from exc

    known_hosts = state_dir / "known_hosts"
    identity = state_dir / "id_ed25519"
    if not identity.is_file() or not known_hosts.is_file():
        raise LauncherError("The dedicated V2 SSH identity or pinned known_hosts file is missing.")
    try:
        pins = [line.split() for line in known_hosts.read_text(encoding="ascii").splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
        host_field = host if port == 22 else f"[{host}]:{port}"
        if len(pins) != 1 or len(pins[0]) < 3 or pins[0][:2] != [host_field, "ssh-ed25519"]:
            raise LauncherError("The V2 known_hosts file must contain the gateway's single ED25519 pin.")
        wire_key = base64.b64decode(pins[0][2], validate=True)
        expected_prefix = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
        if not wire_key.startswith(expected_prefix) or len(wire_key) != len(expected_prefix) + 32:
            raise LauncherError("The V2 ED25519 pin is malformed.")
        observed = "SHA256:" + base64.b64encode(sha256(wire_key).digest()).decode("ascii").rstrip("=")
        if observed != fingerprint:
            raise LauncherError("The V2 ED25519 pin does not match gateway.json.")
    except ValueError as exc:
        raise LauncherError("The V2 known_hosts pin is malformed.") from exc
    return Gateway(host, port, origin.rstrip("/"), account, identity, known_hosts)


def ssh_args(gateway: Gateway) -> list[str]:
    ssh = Path(os.environ["SystemRoot"]) / "System32" / "OpenSSH" / "ssh.exe"
    return [
        str(ssh), "-F", "NUL", "-p", str(gateway.port), "-i", str(gateway.identity),
        "-v", "-N", "-T",
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
        "-o", "PreferredAuthentications=publickey", "-o", "ForwardAgent=no",
        "-o", "ExitOnForwardFailure=yes", "-o", "TCPKeepAlive=yes",
        "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
        "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
        "-o", "CheckHostIP=no", "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "GlobalKnownHostsFile=NUL",
        "-o", f'UserKnownHostsFile="{gateway.known_hosts.as_posix()}"',
        "-R", FORWARD, f"{gateway.account}@{gateway.host}",
    ]


def kernel_call(kernel, name, result, *arguments):
    function = getattr(kernel, name)
    function.restype = result
    function.argtypes = arguments
    return function


@contextmanager
def single_launcher(kernel):
    create = kernel_call(kernel, "CreateMutexW", wt.HANDLE, ct.c_void_p, wt.BOOL, wt.LPCWSTR)
    close = kernel_call(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
    ct.set_last_error(0)
    handle = create(None, False, TUNNEL_MUTEX)
    if not handle:
        raise ct.WinError(ct.get_last_error())
    try:
        if ct.get_last_error() == 183:
            raise LauncherError("The V2 tunnel supervisor is already running.", "already-running")
        yield
    finally:
        close(handle)


def attach_cleanup_job(kernel) -> None:
    create = kernel_call(kernel, "CreateJobObjectW", wt.HANDLE, ct.c_void_p, wt.LPCWSTR)
    update = kernel_call(kernel, "SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
    get_self = kernel_call(kernel, "GetCurrentProcess", wt.HANDLE)
    assign = kernel_call(kernel, "AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
    close = kernel_call(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
    handle = create(None, None)
    if not handle:
        raise ct.WinError(ct.get_last_error())
    limits = JobInformation()
    limits.limits.flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not update(handle, 9, ct.byref(limits), ct.sizeof(limits)) or not assign(handle, get_self()):
        error = ct.get_last_error()
        close(handle)
        raise LauncherError(f"Windows could not enable the child-process cleanup guard (error {error}).")
    # The non-inherited handle lives until interpreter exit. Abruptly closing
    # this console releases the handle and terminates any remaining descendants.


def port_is_open() -> bool:
    with suppress(OSError), socket.create_connection(LOOPBACK, timeout=0.3):
        return True
    return False


def backend_is_ready() -> bool:
    connection = HTTPConnection(*LOOPBACK, timeout=0.4)
    try:
        connection.request("GET", ENDPOINT.path)
        response = connection.getresponse()
        challenge = response.getheader("WWW-Authenticate") or ""
        return response.status == 401 and (challenge == "Bearer" or challenge.startswith("Bearer "))
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def wait_for_backend(backend: subprocess.Popen | None, stop: threading.Event) -> None:
    deadline = time.monotonic() + 15
    while not stop.is_set():
        if backend is not None and backend.poll() is not None:
            raise LauncherError("The local V2 service stopped before becoming ready.", "backend-exited")
        if backend_is_ready():
            return
        if time.monotonic() >= deadline:
            raise LauncherError(
                f"The authenticated V2 listener is not ready on {ENDPOINT.bind_host}:{ENDPOINT.bind_port}."
            )
        stop.wait(0.2)


def stop_process(process: subprocess.Popen, *, graceful: bool = False, pipe_control: bool = False) -> None:
    if process.poll() is not None:
        return
    if graceful:
        if pipe_control and process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        else:
            with suppress(OSError):
                process.send_signal(signal.CTRL_BREAK_EVENT)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=8)
            return
    with suppress(OSError):
        process.terminate()
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=3)


def start_backend(gui: bool = False) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(APP_DIRECTORY / "src"), "PYTHONUTF8": "1"}
    browser_path = APP_DIRECTORY / ".state" / "playwright"
    if browser_path.is_dir():
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_path)
    command = [sys.executable, "-m", "gemini_computer_use", "serve", "--access-mode", "safe"]
    options = {}
    if gui:
        command.append("--stop-on-stdin")
        options = {
            "stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL,
            "text": True, "encoding": "utf-8", "errors": "replace", "bufsize": 1,
        }
    return subprocess.Popen(
        command, cwd=APP_DIRECTORY, env=env, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, **options,
    )


def observe_ssh_lines(process: subprocess.Popen, confirmed: threading.Event, gui: bool) -> None:
    if process.stderr is None:
        return
    with process.stderr:
        for line in process.stderr:
            if f"remote forward success for: listen {ENDPOINT.tunnel_host}:{ENDPOINT.tunnel_port}" in line:
                confirmed.set()
                if not gui:
                    print("The V2 SSH gateway confirmed its loopback listener.", flush=True)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


def _response_is_oauth_challenge(response) -> bool:
    challenge = response.headers.get("WWW-Authenticate", "") if getattr(response, "headers", None) else ""
    return getattr(response, "code", None) == 401 and "bearer" in challenge.lower()


def _oauth_metadata_candidates(endpoint: str) -> list[str]:
    parsed = urlsplit(endpoint)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    candidates = []
    if path:
        candidates.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    candidates.append(f"{origin}/.well-known/oauth-protected-resource")
    return candidates


def _probe_oauth_protected_resource(opener, endpoint: str) -> bool:
    for metadata_url in _oauth_metadata_candidates(endpoint):
        request = Request(metadata_url, method="GET", headers={"Accept": "application/json"})
        try:
            with opener.open(request, timeout=5) as response:
                if getattr(response, "status", getattr(response, "code", None)) != 200:
                    continue
                raw = response.read(65_537)
            if len(raw) > 65_536:
                continue
            payload = json.loads(raw)
            if isinstance(payload, dict) and "resource" in payload:
                return True
        except (OSError, HTTPException, ValueError, TypeError):
            continue
    return False


def gateway_is_ready(endpoint: str, access_mode: str = "safe") -> bool:
    routes = [build_opener(ProxyHandler({}), NoRedirect)]
    if getproxies().get("https"):
        routes.append(build_opener(NoRedirect))
    if access_mode == "full":
        request = Request(endpoint, method="GET", headers={"Accept": "application/json"})
        for opener in routes:
            response = None
            try:
                response = opener.open(request, timeout=5)
            except HTTPError as error:
                response = error
            except (OSError, HTTPException, ValueError):
                continue
            try:
                if _response_is_oauth_challenge(response):
                    return True
            finally:
                response.close()
        return False

    version = "2026-07-28"
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "server/discover",
        "params": {"_meta": {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {},
        }},
    }
    request = Request(endpoint, data=json.dumps(payload).encode("ascii"), headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "Mcp-Protocol-Version": version, "Mcp-Method": "server/discover",
    })
    for opener in routes:
        try:
            with opener.open(request, timeout=5) as response:
                data = response.read(65_537)
            if len(data) > 65_536:
                continue
            for line in data.splitlines():
                if line.startswith(b"data: "):
                    data = line[6:]
                    break
            reply = json.loads(data)
            if reply["id"] == 1 and version in reply["result"]["supportedVersions"]:
                return True
        except HTTPError as error:
            try:
                if _response_is_oauth_challenge(error):
                    return True
                if error.code in {401, 404, 405} and _probe_oauth_protected_resource(opener, endpoint):
                    return True
            finally:
                error.close()
        except (OSError, HTTPException, KeyError, TypeError, ValueError):
            continue
    return False


def observe_existing_service(endpoint: str, stop: threading.Event, access_mode: str = "safe") -> None:
    """Show health for a separately supervised service without controlling it."""
    report(True, "external")
    previous = None
    while not stop.is_set():
        if not backend_is_ready():
            break
        ready = gateway_is_ready(endpoint) if access_mode == "safe" else gateway_is_ready(endpoint, access_mode)
        if stop.is_set():
            break
        if ready != previous:
            report(True, "online" if ready else "reconnecting", "" if ready else "gateway-check")
            previous = ready
        stop.wait(5 if ready else 2)


def confirm_gateway(
    endpoint: str, ssh: subprocess.Popen, stop: threading.Event, attempt_done: threading.Event,
    reconnect: threading.Event, refresh_allowed_at: float, *, gui: bool, access_mode: str = "safe",
) -> None:
    last_ready = None
    misses = 0
    first_miss = None
    while not stop.is_set() and not attempt_done.is_set() and ssh.poll() is None:
        ready = gateway_is_ready(endpoint) if access_mode == "safe" else gateway_is_ready(endpoint, access_mode)
        if stop.is_set() or attempt_done.is_set() or ssh.poll() is not None:
            return
        if ready:
            misses = 0
            first_miss = None
            if last_ready is not True:
                report(gui, "online")
                last_ready = True
        else:
            misses += 1
            now = time.monotonic()
            if first_miss is None:
                first_miss = now
            if misses >= 3 and last_ready is not False:
                report(gui, "reconnecting", "gateway-check")
                last_ready = False
            if misses >= 4 and now - first_miss >= 15 and now >= refresh_allowed_at:
                if backend_is_ready():
                    reconnect.set()
                    return
        attempt_done.wait(15 if ready else 5)


def supervise_tunnel(
    gateway: Gateway, backend: subprocess.Popen | None, stop: threading.Event, endpoint: str | None = None,
    *, initial_ssh: subprocess.Popen | None = None, access_mode: str = "safe",
) -> None:
    gui = endpoint is not None
    if not gui:
        with suppress(LauncherError, OSError):
            endpoint = read_public_url(APP_DIRECTORY / ".state" / "ssh-v2", gateway.origin)
    retry = 2
    first_attempt = True
    refresh_allowed_at = 0.0
    while not stop.is_set():
        if (backend is not None and backend.poll() is not None) or not backend_is_ready():
            raise LauncherError("The local V2 service stopped. The tunnel is closed.", "backend-exited")
        if gui and first_attempt:
            report(True, "connecting")
        if not gui:
            print("Connecting the dedicated V2 SSH tunnel…", flush=True)
        first_attempt = False
        started = time.monotonic()
        if initial_ssh is not None:
            ssh, initial_ssh = initial_ssh, None
        else:
            ssh = start_ssh(gateway)
        confirmed = threading.Event()
        attempt_done = threading.Event()
        reconnect = threading.Event()
        observer = threading.Thread(target=observe_ssh_lines, args=(ssh, confirmed, gui), daemon=True)
        observer.start()
        next_probe = started + 2
        gateway_probe_started = False
        try:
            while not stop.wait(0.5) and ssh.poll() is None:
                if backend is not None and backend.poll() is not None:
                    raise LauncherError("The local V2 service stopped. The tunnel is closed.", "backend-exited")
                if backend is None and time.monotonic() >= next_probe:
                    if not backend_is_ready():
                        raise LauncherError("The local V2 service stopped. The tunnel is closed.", "backend-exited")
                    next_probe = time.monotonic() + 2
                if endpoint is not None and confirmed.is_set() and not gateway_probe_started:
                    gateway_probe_started = True
                    probe_options = {"gui": gui}
                    if access_mode != "safe":
                        probe_options["access_mode"] = access_mode
                    threading.Thread(
                        target=confirm_gateway, args=(endpoint, ssh, stop, attempt_done, reconnect, refresh_allowed_at),
                        kwargs=probe_options, daemon=True,
                    ).start()
                if reconnect.is_set():
                    refresh_allowed_at = time.monotonic() + 90
                    if not gui:
                        print("Protected HTTPS probes failed repeatedly. Refreshing only the SSH forward.", flush=True)
                    break
        finally:
            attempt_done.set()
            stop_process(ssh)
            observer.join(timeout=1)
        if stop.is_set():
            return
        if confirmed.is_set() and time.monotonic() - started > 60:
            retry = 2
        if gui:
            report(True, "reconnecting", "ssh-failed")
        else:
            print(f"V2 SSH disconnected. Reconnecting in {retry} seconds.", flush=True)
        for _ in range(retry * 2):
            if stop.wait(0.5):
                return
            if backend is not None and backend.poll() is not None:
                raise LauncherError("The local V2 service stopped. The tunnel is closed.", "backend-exited")
        retry = min(20, retry * 2)


def start_ssh(gateway: Gateway) -> subprocess.Popen:
    return subprocess.Popen(
        ssh_args(gateway), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, errors="replace", creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def validate_public_url(value: str, origin: str) -> str:
    unsafe = not value.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in value)
    if unsafe or "\\" in value or "#" in value:
        raise LauncherError("The stored V2 URL is invalid.")
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.netloc != urlsplit(origin).netloc or parsed.path in ("", "/"):
            raise LauncherError("The stored V2 URL is outside its approved HTTPS origin or has no endpoint path.")
    except ValueError as exc:
        raise LauncherError("The stored V2 URL is invalid.") from exc
    return value


def read_public_url(state_dir: Path, origin: str) -> str:
    sys.path.insert(0, str(APP_DIRECTORY / "src"))
    from gemini_computer_use.state import dpapi

    try:
        encrypted = (state_dir / "public-url.dpapi").read_bytes()
        value = dpapi(encrypted, protect=False).decode("ascii")
    except (OSError, ValueError) as exc:
        raise LauncherError("The V2 URL cannot be opened with this Windows user's DPAPI credentials.") from exc
    return validate_public_url(value, origin)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tunnel-only", action="store_true", help="Use an already-running local V2 service.")
    mode.add_argument("--plan-only", action="store_true", help="Show the local tunnel plan without starting anything.")
    mode.add_argument("--show-url", action="store_true", help="Show the protected owner-only URL in this terminal.")
    parser.add_argument("--gui", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--access-mode", choices=("safe", "full"), default="safe",
                        help="Select the local service mode; full requires an already-running, locally confirmed service.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.access_mode == "full" and not args.tunnel_only:
        raise LauncherError("Full access must be started in its visible local console before attaching the V2 tunnel.")
    if args.plan_only:
        print(f"V2 account and HTTPS origin come from local .state/ssh-v2/gateway.json; reverse forward {FORWARD}, pinned ED25519, no connection.")
        return 0
    if os.name != "nt":
        raise LauncherError("The public launcher requires Windows.")

    state_dir = APP_DIRECTORY / ".state" / "ssh-v2"
    if args.show_url and not sys.stdout.isatty():
        raise LauncherError("Print the V2 URL only in a local interactive terminal.")
    report(args.gui, "starting")
    try:
        gateway = load_gateway(state_dir)
        endpoint = read_public_url(state_dir, gateway.origin) if args.gui or args.show_url else None
    except (LauncherError, OSError) as error:
        raise LauncherError(str(error), "missing-config") from error
    if args.show_url:
        print(endpoint, flush=True)
        return 0
    if not args.gui:
        print(f"Public MCP gateway origin: {gateway.origin}. Stop with Ctrl+C.", flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGBREAK, lambda *_: stop.set())
    backend = None
    if args.gui:
        threading.Thread(target=watch_gui_input, args=(stop, lambda: backend), daemon=True).start()
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    try:
        with single_launcher(kernel):
            attach_cleanup_job(kernel)
            try:
                if not args.tunnel_only and not stop.is_set():
                    if port_is_open():
                        raise LauncherError(
                            f"Stop the existing {ENDPOINT.bind_host}:{ENDPOINT.bind_port} listener before using this launcher.",
                            "port-busy",
                        )
                    backend = start_backend(args.gui)
                    if args.gui:
                        threading.Thread(target=observe_backend_activity, args=(backend,), daemon=True).start()
                wait_for_backend(backend, stop)
                if not stop.is_set():
                    report(args.gui, "local-ready")
                    supervise_tunnel(gateway, backend, stop, endpoint, access_mode=args.access_mode)
            finally:
                if stop.is_set():
                    report(args.gui, "stopping")
                if backend is not None:
                    stop_process(backend, graceful=True, pipe_control=args.gui)
    except LauncherError as error:
        if not (args.gui and error.reason == "already-running" and backend_is_ready()):
            raise
        observe_existing_service(endpoint, stop, args.access_mode)
    report(args.gui, "stopped")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (LauncherError, OSError) as error:
        if "--gui" in sys.argv[1:]:
            report(True, "error", getattr(error, "reason", "start-failed"))
        else:
            print(f"V2 public launcher: {error}", file=sys.stderr)
        raise SystemExit(1)
