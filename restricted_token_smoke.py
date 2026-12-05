"""Probe Windows restricted-token ACL enforcement on two synthetic files."""

from contextlib import ExitStack
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from gemini_computer_use.windows import _kernel, _winapi


class SidAndAttributes(ct.Structure):
    _fields_ = [("sid", ct.c_void_p), ("attributes", wt.DWORD)]


class StartupInfo(ct.Structure):
    _fields_ = [("cb", wt.DWORD), ("reserved", wt.LPWSTR), ("desktop", wt.LPWSTR), ("title", wt.LPWSTR),
                *((name, wt.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")),
                ("show", wt.WORD), ("reserved_size", wt.WORD), ("reserved_bytes", ct.c_void_p),
                ("stdin", wt.HANDLE), ("stdout", wt.HANDLE), ("stderr", wt.HANDLE)]


class ProcessInfo(ct.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


def verify_process_launch(security, token, folder):
    create = _winapi(security, "CreateProcessAsUserW", wt.BOOL, wt.HANDLE, wt.LPCWSTR, wt.LPWSTR,
                     ct.c_void_p, ct.c_void_p, wt.BOOL, wt.DWORD, ct.c_void_p, wt.LPCWSTR,
                     ct.POINTER(StartupInfo), ct.POINTER(ProcessInfo))
    close = _winapi(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
    wait = _winapi(_kernel, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    get_code = _winapi(_kernel, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, ct.POINTER(wt.DWORD))
    terminate = _winapi(_kernel, "TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    info, startup = ProcessInfo(), StartupInfo()
    startup.cb = ct.sizeof(startup)
    # Exit status verifies that the PowerShell engine initialized under the token.
    command = ct.create_unicode_buffer(f'"{executable}" -NoLogo -NoProfile -NonInteractive -Command "exit 57"')
    if not create(token, str(executable), command, None, None, False, 0x08000000, None, folder,
                  ct.byref(startup), ct.byref(info)):
        raise ct.WinError(ct.get_last_error())
    try:
        if wait(info.process, 8000) != 0:
            terminate(info.process, 1)
            wait(info.process, 2000)
            raise TimeoutError("Restricted PowerShell did not finish.")
        status = wt.DWORD()
        if not get_code(info.process, ct.byref(status)):
            raise ct.WinError(ct.get_last_error())
        if status.value != 57:
            raise RuntimeError(f"Restricted PowerShell initialization failed (exit 0x{status.value:08X}).")
    finally:
        close(info.thread)
        close(info.process)


def verify():
    security = ct.WinDLL("advapi32", use_last_error=True)
    close = _winapi(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
    free = _winapi(_kernel, "LocalFree", ct.c_void_p, ct.c_void_p)
    process = _winapi(_kernel, "GetCurrentProcess", wt.HANDLE)
    open_token = _winapi(security, "OpenProcessToken", wt.BOOL, wt.HANDLE, wt.DWORD, ct.POINTER(wt.HANDLE))
    parse_sid = _winapi(security, "ConvertStringSidToSidW", wt.BOOL, wt.LPCWSTR, ct.POINTER(ct.c_void_p))
    restrict = _winapi(security, "CreateRestrictedToken", wt.BOOL, wt.HANDLE, wt.DWORD, wt.DWORD,
                       ct.c_void_p, wt.DWORD, ct.c_void_p, wt.DWORD, ct.POINTER(SidAndAttributes), ct.POINTER(wt.HANDLE))
    assume = _winapi(security, "ImpersonateLoggedOnUser", wt.BOOL, wt.HANDLE)
    revert = _winapi(security, "RevertToSelf", wt.BOOL)
    descriptor = _winapi(security, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wt.BOOL,
                         wt.LPCWSTR, wt.DWORD, ct.POINTER(ct.c_void_p), ct.c_void_p)
    set_security = _winapi(security, "SetFileSecurityW", wt.BOOL, wt.LPCWSTR, wt.DWORD, ct.c_void_p)
    open_file = _winapi(_kernel, "CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p,
                        wt.DWORD, wt.DWORD, wt.HANDLE)
    invalid_handle = ct.c_void_p(-1).value

    def require(value):
        if not value:
            raise ct.WinError(ct.get_last_error())

    with TemporaryDirectory() as folder, ExitStack() as cleanup:
        allowed, denied = Path(folder) / "allowed.txt", Path(folder) / "denied.txt"
        allowed.write_text("synthetic allowed", encoding="ascii")
        denied.write_text("synthetic denied", encoding="ascii")
        for path, sddl in ((allowed, "D:P(A;;GA;;;WD)(A;;GR;;;RC)"), (denied, "D:P(A;;GA;;;WD)")):
            sd = ct.c_void_p()
            require(descriptor(sddl, 1, ct.byref(sd), None))
            cleanup.callback(free, sd)
            require(set_security(str(path), 4, sd))  # DACL_SECURITY_INFORMATION
        original, limited = wt.HANDLE(), wt.HANDLE()
        require(open_token(process(), 0xF, ct.byref(original)))
        cleanup.callback(close, original)
        sid = ct.c_void_p()
        require(parse_sid("S-1-5-12", ct.byref(sid)))
        cleanup.callback(free, sid)
        guard = SidAndAttributes(sid, 0)
        require(restrict(original, 1, 0, None, 0, None, 1, ct.byref(guard), ct.byref(limited)))
        cleanup.callback(close, limited)
        require(assume(limited))
        try:
            for path, access, expected in ((allowed, 0x80000000, True), (allowed, 0x40000000, False),
                                           (denied, 0x80000000, False), (denied, 0x40000000, False)):
                result = open_file(str(path), access, 7, None, 3, 0, None)  # OPEN_EXISTING
                if result != invalid_handle:
                    close(result)
                    assert expected, (path.name, access)
                else:
                    assert not expected and ct.get_last_error() == 5, (path.name, ct.get_last_error())
        finally:
            require(revert())
        if "--launch" in sys.argv:
            verify_process_launch(security, limited, folder)
    print("Restricted token obeyed synthetic ACL read and write boundaries.")


if __name__ == "__main__":
    verify()
