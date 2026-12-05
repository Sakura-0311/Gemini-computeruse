"""Parent-side proxy that runs the isolated browser in a disposable child process.

The proxy mirrors the public surface of :class:`~gemini_computer_use.browser.IsolatedBrowser`
so callers do not change, but every call is executed by a freshly spawned child. The
child is created when a session starts and destroyed when it closes, which is what
removes the fragile "second driver attach in the same process" path entirely.
"""

from __future__ import annotations

from contextlib import suppress
import inspect
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from .browser import BrowserError, IsolatedBrowser, _DRIVER_LOG_LIMIT, _driver_log_path, parse_upstream_proxy
from .worker_job import WorkerJob, guard_worker, start_python_worker
from .browser_host import _decode

logger = logging.getLogger(__name__)

READY_TIMEOUT_SECONDS = 15.0
"""Gemini's requirement: the handshake gets a hard cap, then the tree is killed."""

RESTART_BUDGET = 3
RESTART_WINDOW_SECONDS = 300.0

_MUTATING = frozenset({"navigate", "scroll", "click_ref", "click_role", "type_ref", "type_label", "download"})
_TIMEOUTS = {"snapshot": 120.0, "navigate": 90.0, "download": 300.0, "begin_handoff": 300.0, "text_matches": 1.0}
_DEFAULT_TIMEOUT = 60.0
_SENSITIVE = ("lease", "token", "secret", "password", "credential", "authorization")
_CREATE_NO_WINDOW = 0x08000000


def _as_spec(upstream: str | tuple[str, int] | None) -> str | None:
    if isinstance(upstream, str):
        return upstream
    if isinstance(upstream, tuple) and len(upstream) == 2:
        return f"http://{upstream[0]}:{upstream[1]}"
    return None


def _child_environment() -> dict[str, str]:
    """Inherit the environment minus anything that could carry a credential.

    The child only needs the interpreter, the Playwright browser path and the usual
    Windows plumbing, so a name-based strip is both sufficient and easy to audit.
    """
    environment = {}
    for name, value in os.environ.items():
        lowered = name.casefold()
        if any(word in lowered for word in _SENSITIVE):
            continue
        environment[name] = value
    package_root = str(Path(__file__).resolve().parent.parent)
    environment["PYTHONPATH"] = package_root
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def _commit_headroom() -> str:
    """Report how much commit charge is left, which is what a silent exit really means."""
    if os.name != "nt":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return ""
        free = status.ullAvailPageFile // (1024 * 1024)
        total = status.ullTotalPageFile // (1024 * 1024)
        return f"commit_free={free}MB commit_limit={total}MB"
    except (OSError, AttributeError, ValueError):
        return ""


def _explain_silent_exit(code: int | None) -> str:
    """Turn a child that died without a word into something the operator can act on.

    A host that never reaches its own first line, writes no stderr and exits with a
    Windows status is not a browser problem: the process could not be brought up at
    all. Naming the likely cause is the difference between "restart the service" and
    "this machine is out of commit charge".
    """
    headroom = _commit_headroom()
    detail = f"({headroom})" if headroom else ""
    if code == 5:
        return ("the host process was refused before Python started, which on Windows "
                f"usually means the machine cannot commit memory for a new process {detail}")
    return f"the host process ended before Python started {detail}"


def _terminate(process: subprocess.Popen, job: WorkerJob | None = None) -> bool:
    """Terminate the session's own Job and confirm both tree and host exit."""
    tree_confirmed = True
    if job is not None:
        tree_confirmed = False
        try:
            job.terminate()
            tree_confirmed = job.wait_for_exit(3.0)
        except OSError:
            pass
        finally:
            job.stop()
    if process.poll() is None:
        with suppress(OSError):
            process.kill()
    host_confirmed = False
    try:
        process.wait(timeout=10)
        host_confirmed = True
    except (subprocess.TimeoutExpired, OSError):
        pass
    for pipe in (process.stdin, process.stdout, process.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except (OSError, ValueError):
            pass
    confirmed = tree_confirmed and host_confirmed
    if not confirmed:
        logger.warning("Browser host Job did not confirm exit (pid=%s, tree=%s, host=%s).",
                       process.pid, tree_confirmed, host_confirmed)
    return confirmed


class HostedBrowser:
    """Same contract as ``IsolatedBrowser``, executed by a recyclable child process."""

    HANDOFF_TIMEOUT_SECONDS = IsolatedBrowser.HANDOFF_TIMEOUT_SECONDS

    def __init__(
        self,
        allowed_hosts: Iterable[str],
        download_root: Path | None = None,
        *,
        timeout_ms: int = 10_000,
        headless: bool = False,
        channel: str | None = None,
        download_boundary: Path | None = None,
        upstream_proxy: str | tuple[str, int] | None = None,
        python: str | None = None,
        stub: bool = False,
        stall: float = 0.0,
    ) -> None:
        if channel not in (None, "chrome", "msedge"):
            raise ValueError("The isolated browser channel must be chrome or msedge.")
        self.allowed_hosts = frozenset(allowed_hosts)
        self.download_root = download_root
        self.download_boundary = download_boundary
        self.timeout_ms = max(1000, min(30_000, timeout_ms))
        self.default_headless = headless
        self.channel = channel
        self.upstream_proxy = parse_upstream_proxy(upstream_proxy)
        self._upstream_spec = _as_spec(upstream_proxy)
        self._python = python or None
        self._stub = stub
        self._stall = stall

        self._process: subprocess.Popen | None = None
        self._job: WorkerJob | None = None
        self._driver_pid: int | None = None
        self.on_disconnect: Callable[[], None] | None = None
        self._reader: threading.Thread | None = None
        self._lines: queue.Queue = queue.Queue()
        self._next_id = 0
        self._lock = threading.RLock()
        self._running = False
        self.verified = False
        self._crashes: list[float] = []
        self._stderr_tail = ""
        self._drain_thread: threading.Thread | None = None

    # ---- mirrored read-only state -------------------------------------------------

    @property
    def running(self) -> bool:
        process = self._process
        return bool(self._running and process is not None and process.poll() is None)

    def check_running(self) -> bool:
        """Refresh the live browser before deciding whether a new session can start."""
        with self._lock:
            process = self._process
            if process is None:
                return False
            if self.running and not self._driver_exited():
                try:
                    self._refresh()
                except BrowserError:
                    pass
                else:
                    if self.running and not self._driver_exited():
                        return True
            self._disconnect(process)
            return False

    def _driver_exited(self) -> bool:
        return bool(self._job and self._driver_pid is not None and self._job.member_exited(self._driver_pid))

    @property
    def headless(self) -> bool | None:
        return self.default_headless if self._running else None

    # ---- lifecycle ----------------------------------------------------------------

    def start(self, profile: Path | None = None, *, headless: bool | None = None) -> dict[str, str]:
        with self._lock:
            if self.running:
                return {"state": "ready"}
            self._spawn()
            options: dict[str, Any] = {}
            if profile is not None:
                options["profile"] = str(profile)
            if headless is not None:
                options["headless"] = headless
            try:
                result = self._call("start", **options)
                self._refresh()
                if not self.running or (not self._stub and self._driver_pid is None):
                    raise BrowserError.disconnected()
                if self._driver_pid is not None:
                    threading.Thread(target=self._watch_driver, args=(self._process, self._job, self._driver_pid),
                                     name="browser-driver-watch", daemon=True).start()
            except BaseException:
                self._dispose()
                raise
            return result if isinstance(result, dict) else {"state": "ready"}

    def close(self) -> dict[str, str]:
        with self._lock:
            self._running = False
            if self._process is not None:
                with suppress(BrowserError, OSError, ValueError):
                    self._call("shutdown", timeout=3.0)
            self._dispose()
            return {"state": "closed"}

    def _dispose(self) -> None:
        process, self._process = self._process, None
        job, self._job = self._job, None
        self._running = self.verified = False
        self._driver_pid = None
        if process is not None:
            _terminate(process, job)
        elif job is not None:
            job.stop()

    def _disconnect(self, process: subprocess.Popen, *, host_crashed: bool = False) -> None:
        with self._lock:
            if self._process is not process:
                return
            if host_crashed:
                self._note_crash()
            self._dispose()
        if self.on_disconnect is not None:
            self.on_disconnect()

    def _watch_driver(self, process: subprocess.Popen, job: WorkerJob, pid: int) -> None:
        if job.member_exited(pid, timeout_ms=0xFFFFFFFF):
            self._disconnect(process)

    def stop(self) -> dict[str, str]:
        """Allow a caller to recycle the child without changing the public surface."""
        return self.close()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def forward(*arguments: Any, **options: Any) -> Any:
            with self._lock:
                return self._call(name, *arguments, **options)

        return forward

    # ---- protocol ----------------------------------------------------------------

    def _spawn(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self._dispose()
        self._crashes = [stamp for stamp in self._crashes if time.monotonic() - stamp < RESTART_WINDOW_SECONDS]
        if len(self._crashes) >= RESTART_BUDGET:
            raise BrowserError(
                "The isolated browser host keeps failing; restart the desktop service to recover.",
                code="driver_unavailable",
            )
        spec = {
            "allowed_hosts": sorted(self.allowed_hosts),
            "channel": self.channel,
            "headless": self.default_headless,
            "upstream_proxy": self._upstream_spec,
            "download_root": str(self.download_root) if self.download_root else None,
            "download_boundary": str(self.download_boundary) if self.download_boundary else None,
            "timeout_ms": self.timeout_ms,
        }
        extra: list[str] = []
        if self._stub:
            extra.append("--stub")
        if self._stall > 0:
            extra.extend(["--stall", str(self._stall)])
        self._stderr_tail = ""
        self._launch_note(f"about to launch extra={extra} base={sys._base_executable}")
        job = WorkerJob()
        process = None
        try:
            process = self._launch(extra)
            if self._python is not None:
                guard_worker(process)
            job.add_process(process.pid)
        except OSError as error:
            if process is not None:
                _terminate(process, job)
            else:
                job.stop()
            self._launch_note(f"LAUNCH RAISED {type(error).__name__}: {error}")
            raise BrowserError("The isolated browser host could not be started.",
                               code="browser_host_unavailable") from error
        self._launch_note(f"launched pid={process.pid} poll={process.poll()}")

        self._process = process
        self._job = job
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._pump, args=(process, self._lines),
                                        name="browser-host-reader", daemon=True)
        self._reader.start()
        self._drain_thread = threading.Thread(target=self._drain_stderr, args=(process,),
                                              name="browser-host-stderr", daemon=True)
        self._drain_thread.start()
        try:
            self._handshake(spec)
        except BaseException:
            self._dispose()
            raise

    def _launch_note(self, message: str) -> None:
        """Record the launch attempt itself; a child that never starts leaves no trace."""
        try:
            import tempfile

            folder = Path(tempfile.gettempdir()) / "gemini-computer-use"
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / "browser-host-launch.log").open("a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%H:%M:%S')} parent={os.getpid()} {message}\n")
        except OSError:
            pass

    def _launch(self, extra: list[str]) -> subprocess.Popen:
        """Start the child the same way every other worker in this project starts.

        The venv python.exe is a launcher that re-executes the base interpreter; inside
        the worker's kill-on-close Job that hand-off is refused, and the child dies with
        exit code 5 without writing a byte. Spawning the base interpreter directly, with
        the paths passed explicitly, is what the capture, OCR and background workers
        already rely on for the same reason.
        """
        if self._python is not None:
            return subprocess.Popen(
                [self._python, "-m", "gemini_computer_use.browser_host", *extra],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", bufsize=1,
                env=_child_environment(),
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        return start_python_worker("gemini_computer_use.browser_host", *extra,
                                   stderr=subprocess.PIPE, text=True)

    def _drain_stderr(self, process: subprocess.Popen) -> None:
        """Keep the child's last words, and mirror them into the capped driver log.

        A child that dies before the handshake used to leave nothing behind at all.
        Capturing stderr in the parent means the failure can name its own cause
        instead of surfacing as one generic "stopped during startup".
        """
        log = None
        try:
            path = _driver_log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > _DRIVER_LOG_LIMIT:
                path.unlink()
            log = path.open("ab", buffering=0)
        except OSError:
            log = None
        tail: list[str] = []
        try:
            assert process.stderr is not None
            for line in process.stderr:
                tail.append(line.rstrip())
                tail = tail[-40:]
                if log is not None:
                    try:
                        log.write(line.encode("utf-8", "replace"))
                    except (OSError, ValueError):
                        log = None
        except (OSError, ValueError):
            pass
        finally:
            if log is not None:
                try:
                    log.close()
                except OSError:
                    pass
            self._stderr_tail = " | ".join(item for item in tail if item)[-1000:]

    def _diagnosis(self, process: subprocess.Popen | None) -> str:
        """Name the child's exit state so the failure is actionable.

        The stderr drain runs on its own thread, so reading its tail immediately can
        miss the very lines that explain the failure. Waiting for that thread first is
        what turns a silent exit into a readable one.
        """
        if process is None:
            return ""
        if process.poll() is None:
            try:
                process.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                return ""
        drain = getattr(self, "_drain_thread", None)
        if drain is not None:
            drain.join(timeout=3.0)
        note = f" exit={process.returncode}"
        if self._stderr_tail:
            note += f" stderr={self._stderr_tail}"
        if not self._stderr_tail:
            note += " " + _explain_silent_exit(process.returncode)
        self._write_diagnosis(process, note)
        return note

    def _write_diagnosis(self, process: subprocess.Popen, note: str) -> None:
        """Persist the full launch context; the error string is deliberately short."""
        try:
            import tempfile

            folder = Path(tempfile.gettempdir()) / "gemini-computer-use"
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / "browser-host-launch.log").open("a", encoding="utf-8") as handle:
                handle.write(
                    f"--- {time.strftime('%H:%M:%S')} parent_pid={os.getpid()} child_pid={process.pid}\n"
                    f"note={note}\n"
                    f"stderr_tail={self._stderr_tail}\n"
                )
        except OSError:
            pass

    def _handshake(self, spec: dict[str, Any]) -> None:
        process = self._process
        assert process is not None and process.stdin is not None
        try:
            process.stdin.write(json.dumps(spec) + "\n")
            process.stdin.flush()
            self._launch_note(f"spec written to pid={process.pid} poll={process.poll()}")
        except (OSError, ValueError) as error:
            self._launch_note(f"SPEC WRITE FAILED pid={process.pid} {type(error).__name__}: {error}")
            raise BrowserError("The isolated browser host stopped during startup.",
                               code="browser_host_lost") from error
        try:
            line = self._lines.get(timeout=READY_TIMEOUT_SECONDS)
        except queue.Empty:
            note = self._diagnosis(process)
            self._note_crash()
            raise BrowserError(
                "The isolated browser host did not finish starting in time." + note,
                code="browser_host_timeout",
            ) from None
        if line is None:
            note = self._diagnosis(process)
            self._note_crash()
            raise BrowserError("The isolated browser host stopped during startup." + note,
                               code="browser_host_lost")
        try:
            ready = json.loads(line)
        except ValueError:
            self._note_crash()
            raise BrowserError("The isolated browser host sent an unusable reply.",
                               code="browser_host_protocol") from None
        if not ready.get("ready"):
            self._note_crash()
            raise BrowserError(str(ready.get("error") or "The isolated browser host refused to start."),
                               code="driver_unavailable")

    def _pump(self, process: subprocess.Popen, sink: queue.Queue) -> None:
        """Move child output into a queue so a slow call can still be timed out."""
        try:
            assert process.stdout is not None
            for line in process.stdout:
                sink.put(line)
        except (OSError, ValueError):
            pass
        finally:
            sink.put(None)
        if self._running:
            self._disconnect(process, host_crashed=True)

    def _call(self, method: str, *arguments: Any, timeout: float | None = None, **options: Any) -> Any:
        process = self._process
        if process is None:
            raise self._lost(method)
        if process.poll() is not None:
            self._disconnect(process, host_crashed=method != "shutdown")
            raise self._lost(method)
        checks = [value for value in options.values() if callable(value)]
        options = {name: value for name, value in options.items() if not callable(value)}
        options = {**self._positional(method, arguments), **options}
        self._next_id += 1
        identifier = self._next_id
        request = {"id": identifier, "method": method, "args": options}
        try:
            assert process.stdin is not None
            process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (OSError, ValueError) as error:
            self._disconnect(process, host_crashed=method != "shutdown")
            raise self._lost(method) from error

        deadline = time.monotonic() + (timeout or self._timeout_for(method, options))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._disconnect(process, host_crashed=method != "shutdown")
                raise BrowserError("The isolated browser host did not answer in time.",
                                   code="browser_host_timeout",
                                   outcome_unknown=method in _MUTATING)
            for check in checks:
                check()
            try:
                line = self._lines.get(timeout=min(0.25, remaining))
            except queue.Empty:
                continue
            if line is None:
                self._disconnect(process, host_crashed=method != "shutdown")
                raise self._lost(method)
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if reply.get("id") != identifier:
                continue
            if reply.get("ok"):
                return _decode(reply.get("value"))
            error = reply.get("error") or {}
            if error.get("code") == "browser_disconnected":
                self._disconnect(process)
            raise BrowserError(str(error.get("message") or "The isolated browser failed."),
                               code=error.get("code") or "browser_failed",
                               outcome_unknown=bool(error.get("outcome_unknown")))

    def _positional(self, method: str, arguments: tuple[Any, ...]) -> dict[str, Any]:
        """Turn positional arguments into names using the in-process signature.

        Both sides implement the same surface, so the inline class is the single
        source of truth for parameter names and no adapter table can drift.
        """
        if not arguments:
            return {}
        template = getattr(IsolatedBrowser, method, None)
        if template is None:
            raise BrowserError("The isolated browser host does not offer that operation.",
                               code="browser_host_protocol")
        signature = inspect.signature(template)
        try:
            bound = signature.bind_partial(None, *arguments)
        except TypeError as error:
            raise BrowserError(f"The isolated browser rejected the arguments: {error}",
                               code="browser_host_protocol") from error
        names = dict(bound.arguments)
        names.pop(next(iter(signature.parameters)), None)
        return names

    def _lost(self, method: str) -> BrowserError:
        return BrowserError("The isolated browser host stopped unexpectedly.",
                            code="browser_host_lost",
                            outcome_unknown=method in _MUTATING)

    def _timeout_for(self, method: str, options: dict[str, Any]) -> float:
        base = _TIMEOUTS.get(method, _DEFAULT_TIMEOUT)
        idle = options.get("network_idle_timeout_ms")
        if isinstance(idle, (int, float)):
            base += max(0.0, float(idle) / 1000.0)
        return base

    def _note_crash(self) -> None:
        now = time.monotonic()
        self._crashes = [stamp for stamp in self._crashes if now - stamp < RESTART_WINDOW_SECONDS]
        self._crashes.append(now)
        logger.warning("the isolated browser host exited; %s restart(s) in the last %ss",
                       len(self._crashes), int(RESTART_WINDOW_SECONDS))

    def _refresh(self) -> None:
        status = self._call("status", timeout=3.0)
        if isinstance(status, dict):
            self._running = bool(status.get("running"))
            self.verified = bool(status.get("verified"))
            pid = status.get("driver_pid")
            self._driver_pid = pid if type(pid) is int and pid > 0 else None


def select_browser(config: dict, *arguments: Any, **options: Any) -> Any:
    """Build the browser for the configured host mode, defaulting to the child process."""
    mode = config.get("browser_host_mode", "subprocess")
    if mode not in ("subprocess", "inline"):
        raise ValueError("Set browser_host_mode to subprocess or inline in local settings.")
    factory: Callable[..., Any] = IsolatedBrowser if mode == "inline" else HostedBrowser
    return factory(*arguments, **options)
