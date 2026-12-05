"""Narrow, read-only Win32 lookups for an exact process or local service."""

import ctypes as ct
from ctypes import wintypes as wt
from pathlib import PureWindowsPath

from .windows import _kernel, _winapi


_security = ct.WinDLL("advapi32", use_last_error=True)
_open_process = _winapi(_kernel, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_query_image = _winapi(_kernel, "QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD,
                      wt.LPWSTR, ct.POINTER(wt.DWORD))
_close = _winapi(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
_open_manager = _winapi(_security, "OpenSCManagerW", wt.HANDLE, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD)
_open_service = _winapi(_security, "OpenServiceW", wt.HANDLE, wt.HANDLE, wt.LPCWSTR, wt.DWORD)
_close_service = _winapi(_security, "CloseServiceHandle", wt.BOOL, wt.HANDLE)


class _ServiceStatus(ct.Structure):
    _fields_ = [(name, wt.DWORD) for name in (
        "service_type", "current_state", "accepted_controls", "win32_exit_code", "service_exit_code",
        "check_point", "wait_hint",
    )]


_query_service = _winapi(_security, "QueryServiceStatus", wt.BOOL, wt.HANDLE, ct.POINTER(_ServiceStatus))
_SERVICE_STATES = {1: "Stopped", 2: "StartPending", 3: "StopPending", 4: "Running", 5: "ContinuePending",
                   6: "PausePending", 7: "Paused"}


def process_name(pid: int) -> str:
    handle = _open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise OSError("The process is unavailable for status queries.")
    try:
        size = wt.DWORD(32768)
        image = ct.create_unicode_buffer(size.value)
        if not _query_image(handle, 0, image, ct.byref(size)):
            raise OSError("The process status could not be read.")
        return PureWindowsPath(image.value).stem
    finally:
        _close(handle)


def service_state(name: str) -> str:
    manager = _open_manager(None, None, 1)  # SC_MANAGER_CONNECT
    if not manager:
        raise OSError("The local Service Control Manager is unavailable.")
    try:
        service = _open_service(manager, name, 4)  # SERVICE_QUERY_STATUS
        if not service:
            raise OSError("The exact local service is unavailable for status queries.")
        try:
            status = _ServiceStatus()
            if not _query_service(service, ct.byref(status)) or status.current_state not in _SERVICE_STATES:
                raise OSError("The local service status could not be read.")
            return _SERVICE_STATES[status.current_state]
        finally:
            _close_service(service)
    finally:
        _close_service(manager)
