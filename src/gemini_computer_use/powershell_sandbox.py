"""Run trusted, fixed PowerShell diagnostics inside a job-scoped AppContainer."""

from contextlib import ExitStack
import ctypes as ct
from ctypes import wintypes as wt
import msvcrt
import os
from pathlib import Path
import secrets
from subprocess import list2cmdline
import time

from .windows import _kernel, _winapi
from .worker_job import JobLimits, current_job


class SandboxError(RuntimeError):
    """The OS could not enforce or confirm the sandboxed diagnostic."""


class _StartupInfo(ct.Structure):
    _fields_ = [("cb", wt.DWORD), ("reserved", wt.LPWSTR), ("desktop", wt.LPWSTR), ("title", wt.LPWSTR),
                *((name, wt.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")),
                ("show", wt.WORD), ("reserved_size", wt.WORD), ("reserved_bytes", ct.c_void_p),
                ("stdin", wt.HANDLE), ("stdout", wt.HANDLE), ("stderr", wt.HANDLE)]


class _StartupInfoEx(ct.Structure):
    _fields_ = [("startup", _StartupInfo), ("attributes", ct.c_void_p)]


class _ProcessInfo(ct.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


class _Capabilities(ct.Structure):
    _fields_ = [("sid", ct.c_void_p), ("capabilities", ct.c_void_p), ("count", wt.DWORD), ("reserved", wt.DWORD)]


def _check(value):
    if not value:
        raise ct.WinError(ct.get_last_error())
    return value


def run_fixed_diagnostic(source: str, data: bytes, *, cancelled=None, timeout: float = 10) -> tuple[int, bytes]:
    """Launch with zero capabilities and only the explicit input and output handles."""
    if len(data) > 80:
        raise SandboxError("The local diagnostic input exceeds its limit.")
    userenv = ct.WinDLL("userenv", use_last_error=True)
    security = ct.WinDLL("advapi32", use_last_error=True)
    size_t = ct.c_size_t
    ptr = ct.c_void_p
    profile = _winapi(userenv, "CreateAppContainerProfile", ct.c_long, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR,
                      ptr, wt.DWORD, ct.POINTER(ptr))
    remove_profile = _winapi(userenv, "DeleteAppContainerProfile", ct.c_long, wt.LPCWSTR)
    free_sid = _winapi(security, "FreeSid", ptr, ptr)
    initialize = _winapi(_kernel, "InitializeProcThreadAttributeList", wt.BOOL, ptr, wt.DWORD, wt.DWORD, ct.POINTER(size_t))
    update = _winapi(_kernel, "UpdateProcThreadAttribute", wt.BOOL, ptr, wt.DWORD, size_t, ptr, size_t, ptr, ptr)
    delete_attributes = _winapi(_kernel, "DeleteProcThreadAttributeList", None, ptr)
    create_job = _winapi(_kernel, "CreateJobObjectW", wt.HANDLE, ptr, wt.LPCWSTR)
    set_job = _winapi(_kernel, "SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ptr, wt.DWORD)
    assign_job = _winapi(_kernel, "AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
    create = _winapi(_kernel, "CreateProcessW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, ptr, ptr, wt.BOOL, wt.DWORD,
                     ptr, wt.LPCWSTR, ct.POINTER(_StartupInfoEx), ct.POINTER(_ProcessInfo))
    wait = _winapi(_kernel, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    resume = _winapi(_kernel, "ResumeThread", wt.DWORD, wt.HANDLE)
    exit_code = _winapi(_kernel, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, ct.POINTER(wt.DWORD))
    close = _winapi(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
    terminate = _winapi(_kernel, "TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)
    deadline = time.monotonic() + timeout
    name = "GeminiFixedDiagnostic-" + secrets.token_hex(12)
    sid = ptr()
    if profile(name, name, "Temporary local diagnostic sandbox", None, 0, ct.byref(sid)) != 0:
        raise SandboxError("Windows could not create the isolated diagnostic profile.")
    try:
        with ExitStack() as cleanup:
            cleanup.callback(free_sid, sid)
            capabilities = _Capabilities(sid, None, 0, 0)
            size = size_t()
            initialize(None, 2, 0, ct.byref(size))
            attributes = ct.create_string_buffer(size.value)
            _check(initialize(attributes, 2, 0, ct.byref(size)))
            cleanup.callback(delete_attributes, attributes)
            _check(update(attributes, 0, 0x00020009, ct.byref(capabilities), ct.sizeof(capabilities), None, None))
            request_read, request_write = os.pipe()
            request = cleanup.enter_context(os.fdopen(request_read, "rb", buffering=0))
            with os.fdopen(request_write, "wb", buffering=0) as source_pipe:
                source_pipe.write(data)
            response_read, response_write = os.pipe()
            response = cleanup.enter_context(os.fdopen(response_read, "rb", buffering=0))
            child_output = cleanup.enter_context(os.fdopen(response_write, "wb", buffering=0))
            handles = (wt.HANDLE * 2)(msvcrt.get_osfhandle(request.fileno()), msvcrt.get_osfhandle(child_output.fileno()))
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            _check(update(attributes, 0, 0x00020002, handles, ct.sizeof(handles), None, None))
            job = _check(create_job(None, None))
            cleanup.callback(close, job)
            limits = JobLimits()
            limits.limits.flags = 0x2000 | 0x0008 | 0x0100  # kill-on-close, process count, process memory
            limits.limits.active_limit = 1
            limits.process_memory = 256 * 1024 * 1024
            _check(set_job(job, 9, ct.byref(limits), ct.sizeof(limits)))

            system = Path(os.environ["SystemRoot"])
            executable = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
            command = ct.create_unicode_buffer(list2cmdline([
                str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", source,
            ]))
            child_environment = {
                key: os.environ[key] for key in (
                    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "SYSTEMDRIVE", "TEMP", "TMP", "USERPROFILE",
                ) if key in os.environ
            }
            child_environment.update(PATH=str(system / "System32"), SYSTEMROOT=str(system), WINDIR=str(system))
            environment = ct.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(child_environment.items())) + "\0\0")
            info, startup = _ProcessInfo(), _StartupInfoEx()
            startup.startup.cb = ct.sizeof(startup)
            startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = handles[0], handles[1], handles[1]
            startup.attributes = ct.addressof(attributes)
            if cancelled and cancelled():
                raise SandboxError("The local diagnostic was cancelled before execution.")
            _check(create(str(executable), command, None, None, True, 0x08080404, environment, str(executable.parent),
                          ct.byref(startup), ct.byref(info)))
            cleanup.callback(close, info.process)
            cleanup.callback(close, info.thread)
            try:
                child_output.close()
                request.close()
                if parent_job := current_job.get():
                    parent_job.add_handle(info.process)
                _check(assign_job(job, info.process))
                if resume(info.thread) == 0xFFFFFFFF:
                    raise ct.WinError(ct.get_last_error())
                while True:
                    if cancelled and cancelled():
                        raise SandboxError("The local diagnostic was cancelled.")
                    if time.monotonic() >= deadline:
                        raise SandboxError("The local diagnostic timed out.")
                    state = wait(info.process, 50)
                    if state == 0:
                        break
                    if state != 258:
                        raise ct.WinError(ct.get_last_error())
            except BaseException:
                terminate(info.process, 1)
                wait(info.process, 2000)
                raise
            code = wt.DWORD()
            _check(exit_code(info.process, ct.byref(code)))
            return code.value, response.read(129)
    except OSError as error:
        raise SandboxError("Windows could not run the diagnostic inside its required sandbox.") from error
    finally:
        if remove_profile(name) != 0:
            raise SandboxError("Windows could not remove the temporary diagnostic profile.")
