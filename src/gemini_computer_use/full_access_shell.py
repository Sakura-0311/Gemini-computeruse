"""Bounded unelevated Shell processes for a locally activated instance."""

import base64
from contextlib import ExitStack, suppress
import codecs
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
import msvcrt
import os
from pathlib import Path
import re
import subprocess
from subprocess import list2cmdline
import tempfile
from threading import Event, Lock, Thread
import time

from .input_devices import ActionRejected
from .powershell_sandbox import _ProcessInfo, _StartupInfoEx, _check
from .window_security import unelevated_operator
from .windows import _kernel, _winapi
from .worker_job import WorkerJob


_PTR = ct.c_void_p
_SIZE = ct.c_size_t
_OUTPUT_BYTES = 128 * 1024
_PS_ENCODED_LIMIT_BYTES = 24 * 1024
_PS_SCRIPT_MAX_CHARS = 128 * 1024
_PS_UTF8_PREAMBLE = (
    "$OutputEncoding = [Console]::InputEncoding = [Console]::OutputEncoding = "
    "[System.Text.UTF8Encoding]::new($false); "
    "try { chcp 65001 | Out-Null } catch {}\n"
    "$ProgressPreference = 'SilentlyContinue';\n"
)
_initialize = _winapi(_kernel, "InitializeProcThreadAttributeList", wt.BOOL, _PTR, wt.DWORD, wt.DWORD,
                      ct.POINTER(_SIZE))
_update = _winapi(_kernel, "UpdateProcThreadAttribute", wt.BOOL, _PTR, wt.DWORD, _SIZE, _PTR, _SIZE, _PTR, _PTR)
_delete = _winapi(_kernel, "DeleteProcThreadAttributeList", None, _PTR)
_create = _winapi(_kernel, "CreateProcessW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, _PTR, _PTR, wt.BOOL, wt.DWORD,
                  _PTR, wt.LPCWSTR, ct.POINTER(_StartupInfoEx), ct.POINTER(_ProcessInfo))
_wait = _winapi(_kernel, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
_resume = _winapi(_kernel, "ResumeThread", wt.DWORD, wt.HANDLE)
_exit_code = _winapi(_kernel, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, ct.POINTER(wt.DWORD))
_terminate = _winapi(_kernel, "TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)
_close = _winapi(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
_open_thread = _winapi(_kernel, "OpenThread", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_cancel_read = _winapi(_kernel, "CancelSynchronousIo", wt.BOOL, wt.HANDLE)

_DESTRUCTIVE = re.compile(
    r"(?<![\w.-])(?:format(?:-volume)?|diskpart|(?:clear|initialize|set)-disk|"
    r"shutdown|(?:stop|restart)-computer|runas)(?:\.exe)?(?![\w.-])", re.IGNORECASE,
)
_ENVIRONMENT = {
    "APPDATA", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "HOMEDRIVE", "HOMEPATH",
    "LOCALAPPDATA", "NUMBER_OF_PROCESSORS", "PATH", "PATHEXT", "PROCESSOR_ARCHITECTURE",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE",
    "TEMP", "TMP", "USERDOMAIN", "USERNAME", "USERPROFILE",
}


def _prepare_command(engine: str, command: str, system: Path) -> tuple[Path, str, Path | None]:
    if not command.strip() or "\0" in command or engine not in {"cmd", "powershell"}:
        raise ActionRejected("Supply a supported Shell engine and nonempty command.", code="shell_input_invalid")
    if engine == "cmd":
        image = system / "System32/cmd.exe"
        line = list2cmdline([str(image)]) + ' /d /s /c "chcp 65001>nul & ' + command + '"'
        if len(line.encode("utf-16-le")) // 2 > 8191:
            raise ActionRejected("The Shell command exceeds the engine limit.", code="shell_input_invalid")
        return image, line, None

    image = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = _PS_UTF8_PREAMBLE + command
    if len(script) > _PS_SCRIPT_MAX_CHARS:
        raise ActionRejected("The Shell command exceeds the engine limit.", code="shell_input_invalid")
    encoded_bytes = base64.b64encode(script.encode("utf-16-le"))
    if len(encoded_bytes) < _PS_ENCODED_LIMIT_BYTES:
        line = list2cmdline([
            str(image), "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded_bytes.decode("ascii"),
        ])
        if len(line.encode("utf-16-le")) // 2 <= 32766:
            return image, line, None

    fd, raw_path = tempfile.mkstemp(prefix="gcu-ps-", suffix=".ps1")
    temp_script = Path(raw_path)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"\xef\xbb\xbf" + script.encode("utf-8"))
    except BaseException:
        temp_script.unlink(missing_ok=True)
        raise
    line = list2cmdline([
        str(image), "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-File", str(temp_script),
    ])
    return image, line, temp_script


def _taskkill_tree(pid: int, system: Path) -> None:
    if pid <= 0 or os.name != "nt":
        return
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [str(system / "System32/taskkill.exe"), "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )


def _environment(system: Path) -> ct.Array:
    values = {key: value for key, value in os.environ.items() if key.upper() in _ENVIRONMENT}
    values.update(SystemRoot=str(system), WINDIR=str(system), ComSpec=str(system / "System32/cmd.exe"),
                  PYTHONUTF8="1")
    return ct.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(values.items())) + "\0\0")


class _Drain:
    def __init__(self, source):
        self.source = source
        self.data = bytearray()
        self.truncated = False
        self.failed = False
        self.stopping = Event()
        self.thread = Thread(target=self._read, name="shell-output")

    def _read(self) -> None:
        try:
            while not self.stopping.is_set() and (chunk := self.source.read(16384)):
                remaining = _OUTPUT_BYTES - len(self.data)
                self.data.extend(chunk[:remaining])
                self.truncated |= len(chunk) > remaining
        except OSError:
            self.failed = True

    def text(self) -> str:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        return decoder.decode(self.data, final=not self.truncated)

    def finish(self) -> bool:
        if self.thread.ident is None:
            return True
        self.thread.join(0.5)
        if not self.thread.is_alive():
            return True
        self.failed = True
        self.stopping.set()
        handle = _open_thread(1, False, self.thread.native_id)  # THREAD_TERMINATE
        if handle:
            try:
                until = time.monotonic() + 1.5
                while self.thread.is_alive() and time.monotonic() < until:
                    _cancel_read(handle)
                    self.thread.join(0.025)
            finally:
                _close(handle)
        return not self.thread.is_alive()


@dataclass
class _Running:
    task: str
    job: WorkerJob
    aborted: Event


class ShellPool:
    """One independent, non-breakaway Job, with one gate for resume and revocation."""

    def __init__(self, protected: tuple[Path, ...], *, memory_mib: int, process_limit: int,
                 default_timeout: int, max_timeout: int):
        self.protected = protected
        self.memory_mib = memory_mib
        self.process_limit = process_limit
        self.default_timeout = default_timeout
        self.max_timeout = max_timeout
        self._gate = Lock()
        self._current: _Running | None = None
        self._stopped = False

    def _abort(self, active: _Running) -> None:
        active.aborted.set()
        try:
            active.job.terminate()
        except OSError:
            active.job.stop()

    def stop(self) -> None:
        with self._gate:
            self._stopped = True
            if self._current:
                self._abort(self._current)

    def end_task(self, task: str) -> None:
        with self._gate:
            if self._current and self._current.task == task:
                self._abort(self._current)

    def contains(self, pid: int) -> bool:
        with self._gate:
            return bool(self._current and self._current.job.contains(pid))

    def run(self, task: str, engine: str, command: str, cwd: Path, timeout_s: int | None, live) -> dict:
        normalized = command.casefold().replace("/", "\\").replace('"', "").replace("'", "")
        direct_paths = {str(path).casefold() for path in self.protected}
        direct_paths.update(str(path.relative_to(cwd)).casefold() for path in self.protected
                            if path != cwd and path.is_relative_to(cwd))
        if (_DESTRUCTIVE.search(command) or re.search(r"-verb\s+runas\b", normalized)
                or re.search(r"\\\\\.\\|\\\\\?\\(?:physicaldrive|globalroot|volume\{)|\\device\\harddisk", normalized)
                or re.search(r"(?<![\w.])(?:\.state|desktop-authorization\.json|credential-[\w-]+\.dpapi)(?![\w.])",
                             normalized)
                or any(path in normalized for path in direct_paths)):
            raise ActionRejected("The command explicitly targets a protected system or control-plane operation.",
                                 code="shell_policy_denied")
        timeout = self.default_timeout if timeout_s is None else timeout_s
        if not 1 <= timeout <= self.max_timeout:
            raise ActionRejected("The request exceeds the configured Shell timeout limit.", code="shell_input_invalid")
        if not unelevated_operator():
            raise ActionRejected("Shell execution requires an unelevated Windows operator token.",
                                 code="shell_token_denied")
        system = Path(os.environ["SystemRoot"])
        image, line, temp_script = _prepare_command(engine, command, system)
        try:
            with self._gate:
                if self._stopped or not live():
                    raise ActionRejected("The Shell task is no longer active.", code="operation_cancelled")
                if self._current:
                    raise ActionRejected("A Shell command is already active.", code="operation_busy")
                active = _Running(task, WorkerJob(memory_mib=self.memory_mib, process_limit=self.process_limit), Event())
                self._current = active
            try:
                return self._execute(active, image, line, cwd, system, timeout, live)
            finally:
                with self._gate:
                    try:
                        active.job.stop()
                    finally:
                        self._current = None
        finally:
            if temp_script is not None:
                temp_script.unlink(missing_ok=True)

    def _execute(self, active: _Running, image: Path, line: str, cwd: Path, system: Path, timeout: int, live) -> dict:
        started = time.monotonic()
        deadline = started + timeout
        info = _ProcessInfo()
        with ExitStack() as cleanup:
            stdin = cleanup.enter_context(open(os.devnull, "rb", buffering=0))
            writers, drains = [], []
            for _ in range(2):
                reader, writer = os.pipe()
                drains.append(_Drain(cleanup.enter_context(os.fdopen(reader, "rb", buffering=0))))
                writers.append(cleanup.enter_context(os.fdopen(writer, "wb", buffering=0)))
            handles = (wt.HANDLE * 3)(*(msvcrt.get_osfhandle(stream.fileno()) for stream in (stdin, *writers)))
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            size = _SIZE()
            _initialize(None, 1, 0, ct.byref(size))
            attributes = ct.create_string_buffer(size.value)
            _check(_initialize(attributes, 1, 0, ct.byref(size)))
            cleanup.callback(_delete, attributes)
            _check(_update(attributes, 0, 0x00020002, handles, ct.sizeof(handles), None, None))
            startup = _StartupInfoEx()
            startup.startup.cb = ct.sizeof(startup)
            startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = handles
            startup.attributes = ct.addressof(attributes)
            environment = _environment(system)
            # Extended startup attributes, suspended primary thread, Unicode environment, no console window.
            _check(_create(str(image), ct.create_unicode_buffer(line), None, None, True, 0x08080404,
                           environment, str(cwd), ct.byref(startup), ct.byref(info)))
            cleanup.callback(_close, info.process)
            cleanup.callback(_close, info.thread)
            assigned = False
            code = wt.DWORD()
            status = "completed"
            try:
                for writer in writers:
                    writer.close()
                with self._gate:
                    if active.aborted.is_set() or not live():
                        raise ActionRejected("The Shell task was cancelled before execution.", code="operation_cancelled")
                    active.job.add_handle(info.process)
                    assigned = True
                for drain in drains:
                    drain.thread.start()
                with self._gate:
                    if active.aborted.is_set() or not live():
                        raise ActionRejected("The Shell task was cancelled before execution.", code="operation_cancelled")
                    if time.monotonic() >= deadline:
                        raise ActionRejected("The Shell timed out before execution.", code="shell_start_timeout")
                    if _resume(info.thread) == 0xFFFFFFFF:
                        raise ct.WinError(ct.get_last_error())
                while True:
                    if active.aborted.is_set() or not live():
                        raise ActionRejected("The Shell command was interrupted after dispatch.",
                                             code="action_outcome_unknown", outcome_unknown=True)
                    if time.monotonic() >= deadline:
                        status = "timed_out"
                        break
                    waiting = _wait(info.process, 25)
                    if waiting == 0:
                        if active.aborted.is_set() or not live():
                            raise ActionRejected("The Shell command was interrupted after dispatch.",
                                                 code="action_outcome_unknown", outcome_unknown=True)
                        _check(_exit_code(info.process, ct.byref(code)))
                        break
                    if waiting != 258:
                        raise ct.WinError(ct.get_last_error())
            finally:
                confirmed = False
                if not assigned:
                    if status == "timed_out":
                        _taskkill_tree(info.pid, system)
                    _terminate(info.process, 1)
                    confirmed = _wait(info.process, 2000) == 0
                else:
                    if status == "timed_out":
                        _taskkill_tree(info.pid, system)
                    try:
                        active.job.terminate()
                        confirmed = active.job.wait_for_exit(2)
                    except OSError:
                        pass
                    if not confirmed:
                        _taskkill_tree(info.pid, system)
                        active.job.stop()
                drained = [drain.finish() for drain in drains]
                if not all(drained):
                    raise ActionRejected("Shell output cleanup could not be confirmed.",
                                         code="action_outcome_unknown", outcome_unknown=True)
                if not confirmed:
                    raise ActionRejected("Shell tree exit could not be confirmed.",
                                         code="action_outcome_unknown", outcome_unknown=True)
            if active.aborted.is_set() or not live():
                raise ActionRejected("The Shell command was interrupted after dispatch.",
                                     code="action_outcome_unknown", outcome_unknown=True)
            if any(drain.failed for drain in drains):
                raise ActionRejected("Windows could not drain Shell output.",
                                     code="action_outcome_unknown", outcome_unknown=True)
            stdout, stderr = drains
            return {"status": status, "exit_code": code.value if status == "completed" else None,
                    "outcome": "completed" if status == "completed" else "unknown",
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "stdout": stdout.text(), "stderr": stderr.text(),
                    "stdout_truncated": stdout.truncated, "stderr_truncated": stderr.truncated}
