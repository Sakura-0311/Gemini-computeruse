"""Discover Windows desktop targets and observe a scoped foreground window."""

from __future__ import annotations

import csv
import ctypes
from _ctypes import COMError
from array import array
from collections import deque
from contextlib import contextmanager
from ctypes import wintypes
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path, PureWindowsPath
import ntpath
import re
import subprocess
import sys
import time

from PIL import Image, ImageGrab

from .application_policy import observed_executable_identity
from .background_worker import BackgroundError, request_background
from .ocr_worker import OcrWorker, OcrWorkerError
from .phase_timing import timed
from .screen_marks import count_effective_controls
from .tab_leases import BROWSER_IMAGES, BrowserIdentity
from .worker_job import guard_worker
from .window_security import ordinary_user_process


class WindowsObservationError(RuntimeError):
    def __init__(self, code: str, message: str, *, ocr_stage: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.ocr_stage = ocr_stage

# A window whose UI Automation surface is too sparse to trust for locating a control
# reliably (Electron, Canvas/WebGL hosts, custom-drawn clients that expose only a
# top-level Pane or Document). Detecting this never changes the standard UIA-first
# path for a healthy window -- it only flags when a caller should fall back to OCR
# or a visual grid instead of trusting UIA element identity for input.
_WEAK_UIA_MIN_EFFECTIVE_CONTROLS = 3
_WEAK_UIA_MIN_WINDOW_AREA = 240 * 180
_WEAK_UIA_KNOWN_CLASS_NAMES = frozenset({
    "Chrome_WidgetWin_1",  # Electron / CEF shells. Chrome itself is excluded by process name below.
})
_WEAK_UIA_KNOWN_PROCESS_EXCEPTIONS = frozenset({"chrome.exe", "msedge.exe"})


def weak_uia_window(window: dict, elements, *, allowlist=(), denylist=()) -> bool:
    """Judge whether a window's accessibility surface is too sparse to trust for input.

    window: the observed window dict (needs at least process, class_name, rect).
    elements: the UIA element list from the same observation (as returned by
        WindowsObserver._walk_ui's "elements" key, or an accessibility snapshot's
        "elements" list -- the same shape screen_marks.uia_marks already consumes).
    allowlist/denylist: optional process-name overrides (case-insensitive), e.g. from
        local configuration, that force a known application to never or always be
        treated as weak regardless of the heuristic below.

    This is read-only and side-effect free. It never raises and never degrades a
    normal, UIA-rich window's behavior -- it only returns True for windows that a
    caller should route through a visual or OCR fallback instead.
    """
    process = (window.get("process") or "").casefold()
    if process in {name.casefold() for name in denylist}:
        return True
    if process in {name.casefold() for name in allowlist}:
        return False
    if window.get("class_name") in _WEAK_UIA_KNOWN_CLASS_NAMES and process not in _WEAK_UIA_KNOWN_PROCESS_EXCEPTIONS:
        return True
    rect = window.get("rect") or [0, 0, 0, 0]
    width, height = max(0, rect[2] - rect[0]), max(0, rect[3] - rect[1])
    if width * height < _WEAK_UIA_MIN_WINDOW_AREA:
        return False
    return count_effective_controls(elements) < _WEAK_UIA_MIN_EFFECTIVE_CONTROLS




_MONITOR_CALLBACK = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)
_WINDOW_CALLBACK = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("rect", wintypes.RECT),
        ("work_rect", wintypes.RECT),
        ("flags", wintypes.DWORD),
        ("device", wintypes.WCHAR * 32),
    ]


def _winapi(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


_user = ctypes.WinDLL("user32", use_last_error=True)
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
_dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
_handle = wintypes.HANDLE
_hwnd = wintypes.HWND
_dword = wintypes.DWORD
_bool = wintypes.BOOL
_int = ctypes.c_int
_point = wintypes.POINT
_dword_pointer = ctypes.POINTER(_dword)
_rect_pointer = ctypes.POINTER(wintypes.RECT)
_filetime_pointer = ctypes.POINTER(wintypes.FILETIME)

_input_desktop = _winapi(_user, "OpenInputDesktop", _handle, _dword, _bool, _dword)
_close_desktop = _winapi(_user, "CloseDesktop", _bool, _handle)
_window_station = _winapi(_user, "GetProcessWindowStation", _handle)
_thread_desktop = _winapi(_user, "GetThreadDesktop", _handle, _dword)
_thread_id = _winapi(_kernel, "GetCurrentThreadId", _dword)
_object_info = _winapi(
    _user, "GetUserObjectInformationW", _bool, _handle, _int, ctypes.c_void_p, _dword, _dword_pointer
)
_session_info = _winapi(
    _wts, "WTSQuerySessionInformationW", _bool, _handle, _dword, _int,
    ctypes.POINTER(ctypes.c_void_p), _dword_pointer,
)
_free_wts = _winapi(_wts, "WTSFreeMemory", None, ctypes.c_void_p)
_foreground = _winapi(_user, "GetForegroundWindow", _hwnd)
_console_window = _winapi(_kernel, "GetConsoleWindow", _hwnd)
_set_foreground = _winapi(_user, "SetForegroundWindow", _bool, _hwnd)
_show_window = _winapi(_user, "ShowWindowAsync", _bool, _hwnd, _int)
_enum_windows = _winapi(_user, "EnumWindows", _bool, _WINDOW_CALLBACK, wintypes.LPARAM)
_is_window = _winapi(_user, "IsWindow", _bool, _hwnd)
_visible = _winapi(_user, "IsWindowVisible", _bool, _hwnd)
_minimized = _winapi(_user, "IsIconic", _bool, _hwnd)
_dwm_attribute = _winapi(_dwm, "DwmGetWindowAttribute", ctypes.c_long, _hwnd, _dword, ctypes.c_void_p, _dword)
_window_rect = _winapi(_user, "GetWindowRect", _bool, _hwnd, _rect_pointer)
_client_rect = _winapi(_user, "GetClientRect", _bool, _hwnd, _rect_pointer)
_map_window_points = _winapi(_user, "MapWindowPoints", _int, _hwnd, _hwnd, ctypes.POINTER(_point), wintypes.UINT)
_window_title = _winapi(_user, "GetWindowTextW", _int, _hwnd, wintypes.LPWSTR, _int)
_window_class = _winapi(_user, "GetClassNameW", _int, _hwnd, wintypes.LPWSTR, _int)
_window_style = _winapi(
    _user, "GetWindowLongPtrW" if ctypes.sizeof(ctypes.c_void_p) == 8 else "GetWindowLongW",
    ctypes.c_ssize_t, _hwnd, _int,
)
_window_owner = _winapi(_user, "GetWindowThreadProcessId", _dword, _hwnd, _dword_pointer)
_owned_by = _winapi(_user, "GetWindow", _hwnd, _hwnd, wintypes.UINT)
_display_affinity = _winapi(_user, "GetWindowDisplayAffinity", _bool, _hwnd, _dword_pointer)
_window_from_point = _winapi(_user, "WindowFromPoint", _hwnd, _point)
_ancestor = _winapi(_user, "GetAncestor", _hwnd, _hwnd, wintypes.UINT)
_window_dpi = _winapi(_user, "GetDpiForWindow", wintypes.UINT, _hwnd)
_thread_dpi = _winapi(_user, "SetThreadDpiAwarenessContext", _handle, _handle)
_process_dpi = _winapi(_user, "SetProcessDpiAwarenessContext", _bool, _handle)


def enable_per_monitor_dpi() -> None:
    # A manifest or a host may already have set process DPI. Geometry helpers
    # additionally enter the required thread context before reading bounds.
    _process_dpi(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
_monitor_list = _winapi(
    _user, "EnumDisplayMonitors", _bool, wintypes.HDC, _rect_pointer, _MONITOR_CALLBACK, wintypes.LPARAM
)
_monitor_info = _winapi(_user, "GetMonitorInfoW", _bool, _handle, ctypes.POINTER(_MonitorInfo))
_monitor_dpi = _winapi(ctypes.WinDLL("shcore", use_last_error=True), "GetDpiForMonitor",
                      ctypes.c_long, _handle, ctypes.c_int, _dword_pointer, _dword_pointer)
_open_process = _winapi(_kernel, "OpenProcess", _handle, _dword, _bool, _dword)
_process_image = _winapi(
    _kernel, "QueryFullProcessImageNameW", _bool, _handle, _dword, wintypes.LPWSTR, _dword_pointer
)
_process_times = _winapi(
    _kernel, "GetProcessTimes", _bool, _handle,
    _filetime_pointer, _filetime_pointer, _filetime_pointer, _filetime_pointer,
)
_close_handle = _winapi(_kernel, "CloseHandle", _bool, _handle)

_SENSITIVE_PROCESSES = {
    "consent.exe", "credentialuibroker.exe", "lockapp.exe", "logonui.exe", "securityhealthsystray.exe",
}
_UIA_TYPES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit",
    50005: "Hyperlink", 50006: "Image", 50007: "ListItem", 50008: "List",
    50009: "Menu", 50010: "MenuBar", 50011: "MenuItem", 50013: "RadioButton",
    50012: "ProgressBar", 50014: "ScrollBar", 50015: "Slider", 50016: "Spinner",
    50017: "StatusBar", 50018: "Tab", 50019: "TabItem", 50020: "Text", 50021: "ToolBar",
    50022: "ToolTip", 50023: "Group", 50024: "Tree", 50025: "TreeItem", 50026: "Custom",
    50027: "Thumb", 50028: "DataGrid", 50029: "DataItem", 50030: "Document",
    50031: "SplitButton", 50032: "Window", 50033: "Pane", 50034: "Header",
    50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator",
    50039: "SemanticZoom", 50040: "AppBar",
}


def _rect_values(rect) -> list[int]:
    return [rect.left, rect.top, rect.right, rect.bottom]


def _object_name(handle: int | None) -> str:
    name = ctypes.create_unicode_buffer(128)
    if not handle or not _object_info(handle, 2, name, ctypes.sizeof(name), None):
        return ""
    return name.value.casefold()


def _session_active() -> bool:
    buffer = ctypes.c_void_p()
    size = _dword()
    if not _session_info(None, 0xFFFFFFFF, 8, ctypes.byref(buffer), ctypes.byref(size)):
        return False
    try:
        if not buffer or size.value < ctypes.sizeof(_int):
            return False
        return ctypes.cast(buffer, ctypes.POINTER(_int))[0] == 0  # WTSActive
    finally:
        _free_wts(buffer)


@contextmanager
def _physical_coordinates():
    previous = _thread_dpi(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    if not previous:
        raise WindowsObservationError("dpi_unavailable", "Windows could not resolve physical screen coordinates.")
    try:
        yield
    finally:
        _thread_dpi(previous)


def _read_process(pid: int, *, full_path: bool = False) -> tuple[str, int]:
    handle = _open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return "", 0
    try:
        length = _dword(32768)
        path = ctypes.create_unicode_buffer(length.value)
        image = path.value if _process_image(handle, 0, path, ctypes.byref(length)) else ""
        if image and not full_path:
            image = PureWindowsPath(image).name
        timestamps = [wintypes.FILETIME() for _ in range(4)]
        if not _process_times(handle, *(ctypes.byref(value) for value in timestamps)):
            return image, 0
        created = timestamps[0]
        return image, (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        _close_handle(handle)


def companion_process_identity(pid: int) -> BrowserIdentity | None:
    before, started = _read_process(pid, full_path=True)
    family = BROWSER_IMAGES.get(PureWindowsPath(before).name.casefold())
    if not family or not started or not PureWindowsPath(before).is_absolute() or not ordinary_user_process(pid):
        return None
    if _read_process(pid, full_path=True) != (before, started):
        return None
    return BrowserIdentity(family, ntpath.normcase(ntpath.normpath(before)), pid, started)


def _read_window(hwnd: int | None, *, include_minimized: bool = False) -> dict | None:
    if not hwnd or not _is_window(hwnd) or not _visible(hwnd):
        return None
    minimized = bool(_minimized(hwnd))
    if minimized and not include_minimized:
        return None
    pid = _dword()
    thread = _window_owner(hwnd, ctypes.byref(pid))
    title = ctypes.create_unicode_buffer(257)
    class_name = ctypes.create_unicode_buffer(128)
    rect = wintypes.RECT()
    with _physical_coordinates():
        if not thread or not _window_rect(hwnd, ctypes.byref(rect)):
            return None
        dpi = _window_dpi(hwnd)
    _window_title(hwnd, title, len(title))
    _window_class(hwnd, class_name, len(class_name))
    process, process_started = _read_process(pid.value)
    return {
        "hwnd": hwnd, "pid": pid.value, "thread_id": thread, "process": process,
        "process_started": process_started, "title": title.value, "class_name": class_name.value,
        "rect": _rect_values(rect), "window_visible_rect": _extended_frame_bounds(hwnd) or _rect_values(rect),
        "dpi": dpi, "minimized": minimized, "owner_hwnd": _owned_by(hwnd, 4),  # GW_OWNER
    }


def _eligible_window(hwnd: int) -> dict | None:
    if not hwnd or _ancestor(hwnd, 2) != hwnd:  # GA_ROOT
        return None
    cloaked = _dword()
    if _dwm_attribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) != 0 or cloaked.value:  # DWMWA_CLOAKED
        return None
    window = _read_window(hwnd, include_minimized=True)
    if not window or not window["process_started"] or not window["process"]:
        return None
    if not window["title"].strip() and not (window["owner_hwnd"] and window["class_name"] == "#32770"):
        return None
    if window["process"].casefold() in _SENSITIVE_PROCESSES:
        return None
    left, top, right, bottom = window["rect"]
    return window if right > left and bottom > top else None


def _window_identity(window: dict) -> tuple:
    return tuple(window[field] for field in ("hwnd", "pid", "process_started", "thread_id", "class_name"))


def _client_bounds(hwnd: int) -> list[int]:
    rect = wintypes.RECT()
    with _physical_coordinates():
        if not _client_rect(hwnd, ctypes.byref(rect)):
            raise WindowsObservationError("window_unavailable", "The target window is unavailable.")
        # Map the entire rectangle in device coordinates. Passing both points as
        # one RECT lets Windows normalize the edges of mirrored client layouts.
        ctypes.set_last_error(0)
        offset = _map_window_points(hwnd, None, ctypes.cast(ctypes.byref(rect), ctypes.POINTER(_point)), 2)
        if not offset and ctypes.get_last_error():
            raise WindowsObservationError("window_unavailable", "The target window is unavailable.")
    return _rect_values(rect)


def _extended_frame_bounds(hwnd: int) -> list[int] | None:
    frame = wintypes.RECT()
    if _dwm_attribute(hwnd, 9, ctypes.byref(frame), ctypes.sizeof(frame)) == 0:  # DWMWA_EXTENDED_FRAME_BOUNDS
        return _rect_values(frame)
    return None


def _displays(*, include_dpi: bool = False) -> list[dict]:
    displays = []

    @_MONITOR_CALLBACK
    def collect(monitor, _dc, _bounds, _value):
        info = _MonitorInfo()
        info.size = ctypes.sizeof(info)
        if _monitor_info(monitor, ctypes.byref(info)):
            display = {
                "device": info.device, "rect": _rect_values(info.rect),
                "work_rect": _rect_values(info.work_rect), "primary": bool(info.flags & 1),
                "width": info.rect.right - info.rect.left, "height": info.rect.bottom - info.rect.top,
            }
            if include_dpi:
                x, y = _dword(), _dword()
                valid = _monitor_dpi(monitor, 0, ctypes.byref(x), ctypes.byref(y)) == 0
                display.update(dpi_x=x.value if valid else None, dpi_y=y.value if valid else None)
            displays.append(display)
        return True

    with _physical_coordinates():
        if not _monitor_list(None, None, collect, 0):
            raise WindowsObservationError("displays_unavailable", "Windows could not enumerate the displays.")
    displays.sort(key=lambda display: (not display["primary"], display["rect"]))
    return [{"index": i, **display} for i, display in enumerate(displays, 1)]


@contextmanager
def _automation(*, sta: bool = False):
    # Reads use MTA. Foreground provider actions use a disposable STA process.
    if "comtypes" not in sys.modules and not hasattr(sys, "coinit_flags"):
        sys.coinit_flags = 2 if sta else 0
    import comtypes
    from comtypes import client

    comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED if sta else comtypes.COINIT_MULTITHREADED)
    automation = None
    try:
        uia = client.GetModule("UIAutomationCore.dll")
        automation = client.CreateObject(
            "{e22ad333-b25f-460c-83d0-0581107395c9}", interface=uia.IUIAutomation2,
        )
        automation.ConnectionTimeout = 1000
        automation.TransactionTimeout = 1000
        yield automation
    finally:
        del automation
        comtypes.CoUninitialize()


def _element_data(element, depth: int, *, offscreen: bool | None = None) -> dict:
    control_id = element.CurrentControlType
    protected = bool(element.CurrentIsPassword)
    return {
        "name": "" if protected else (element.CurrentName or "")[:256],
        "automation_id": "" if protected else (element.CurrentAutomationId or "")[:128],
        "control_type": _UIA_TYPES.get(control_id, str(control_id)),
        "rect": _rect_values(element.CurrentBoundingRectangle),
        "enabled": bool(element.CurrentIsEnabled), "offscreen": bool(element.CurrentIsOffscreen) if offscreen is None else offscreen,
        "focused": bool(element.CurrentHasKeyboardFocus), "pid": element.CurrentProcessId, "depth": depth,
        "password": protected, "runtime_id": [] if protected else list(element.GetRuntimeId() or ()),
    }


def _editable(element, data: dict, *, require_focus: bool = True) -> bool:
    from comtypes.gen import UIAutomationClient as uia

    if data["password"] or not data["enabled"] or data["offscreen"] or (require_focus and not data["focused"]):
        return False
    if data["control_type"] not in {"Edit", "Document"} or not element.CurrentIsKeyboardFocusable:
        return False
    if element.GetCurrentPropertyValue(uia.UIA_IsValuePatternAvailablePropertyId):
        pattern = element.GetCurrentPattern(uia.UIA_ValuePatternId)
        return bool(pattern and not pattern.QueryInterface(uia.IUIAutomationValuePattern).CurrentIsReadOnly)
    if element.GetCurrentPropertyValue(uia.UIA_IsTextPatternAvailablePropertyId):
        pattern = element.GetCurrentPattern(uia.UIA_TextPatternId)
        if pattern:
            text_pattern = pattern.QueryInterface(uia.IUIAutomationTextPattern)
            read_only = text_pattern.DocumentRange.GetAttributeValue(uia.UIA_IsReadOnlyAttributeId)
            return read_only is False
    return False


def _in_window(
    automation, root, element, pid: int, *, allow_protected_element: bool = False,
    top_level_hwnd: int | None = None,
) -> bool | None:
    """Check ancestry. A strict scan returns None if its ancestry budget runs out."""
    walker = automation.RawViewWalker
    deadline = time.monotonic() + 0.65
    for depth in range(32):
        if not element:
            return False
        if time.monotonic() >= deadline:
            break
        if element.CurrentProcessId != pid:
            return False
        if element.CurrentIsPassword and not (depth == 0 and allow_protected_element):
            return False
        if top_level_hwnd is not None:
            native_hwnd = element.CurrentNativeWindowHandle
            if native_hwnd and _ancestor(native_hwnd, 2) != top_level_hwnd:  # GA_ROOT excludes owned popups.
                return False
        if automation.CompareElements(element, root):
            return True
        element = walker.GetParentElement(element)
    return None if top_level_hwnd is not None else False


def _scoped_focus(automation, root, pid: int):
    focused = automation.GetFocusedElement()
    if not _in_window(automation, root, focused, pid, allow_protected_element=True):
        return None
    return focused


def _multiline_edit(focused, window: dict, state: dict) -> bool:
    if not state["editable"]:
        return False
    from comtypes.gen import UIAutomationClient as uia

    try:
        hwnd = focused.CurrentNativeWindowHandle
        if hwnd:
            kind = ctypes.create_unicode_buffer(128)
            _window_class(hwnd, kind, len(kind))
            native_class = kind.value.casefold()
            if native_class == "edit" or native_class.startswith("richedit"):
                return bool(_window_style(hwnd, -16) & 0x0004)  # GWL_STYLE, ES_MULTILINE
        if (
            state["control_type"] == "Document"
            and window["process"].casefold() in {"notepad.exe", "winword.exe", "wordpad.exe"}
            and focused.GetCurrentPropertyValue(uia.UIA_IsTextPatternAvailablePropertyId)
        ):
            return True
        return False
    except (COMError, OSError):
        return False


def _focus_metadata(focused, window: dict) -> dict | None:
    if not focused:
        return None
    result = _element_data(focused, 0)
    try:
        result["editable"] = _editable(focused, result)
    except (COMError, OSError):
        result["editable"] = False
    result["multiline"] = _multiline_edit(focused, window, result)
    return result


def _plain_text_range(automation, root, text_range, pid: int, control_types: set[int]) -> bool:
    if not text_range:
        return False
    children = text_range.GetChildren()
    if children and children.Length:
        return False
    enclosing = text_range.GetEnclosingElement()
    return (
        bool(enclosing)
        and enclosing.CurrentControlType in control_types
        and not enclosing.CurrentIsOffscreen
        and _in_window(automation, root, enclosing, pid)
    )


def _provider_text(automation, root, provider, window: dict) -> tuple[str | None, str | None]:
    """Read bounded, visible text ranges only; never read ValuePattern or a clipboard."""
    from comtypes.gen import UIAutomationClient as uia

    control_types = {uia.UIA_TextControlTypeId, uia.UIA_DocumentControlTypeId}
    if window["process"].casefold() == "notepad.exe":
        control_types.add(uia.UIA_EditControlTypeId)
    if (
        not provider or provider.CurrentControlType not in control_types or provider.CurrentIsOffscreen
        or not _in_window(automation, root, provider, window["pid"])
        or not provider.GetCurrentPropertyValue(uia.UIA_IsTextPatternAvailablePropertyId)
    ):
        return None, None
    raw = provider.GetCurrentPattern(uia.UIA_TextPatternId)
    if not raw:
        return None, None
    pattern = raw.QueryInterface(uia.IUIAutomationTextPattern)
    visible = pattern.GetVisibleRanges()
    if not visible:
        return None, None
    deadline = time.monotonic() + 1.0
    visible_parts = []
    proven_visible = []
    remaining = 4096
    for index in range(min(visible.Length, 8)):
        if remaining <= 0 or time.monotonic() >= deadline:
            break
        text_range = visible.GetElement(index)
        if not _plain_text_range(automation, root, text_range, window["pid"], control_types):
            continue
        part = (text_range.GetText(remaining) or "").replace("\x00", "")[:remaining]
        if part:
            visible_parts.append(part)
            remaining -= len(part) + 1
            proven_visible.append(text_range)
    if not visible_parts:
        return None, None
    selected_parts = []
    remaining = 2048
    try:
        selection = pattern.GetSelection() if time.monotonic() < deadline else None
    except (COMError, OSError):
        selection = None
    for index in range(min(selection.Length, 4) if selection else 0):
        if remaining <= 0 or time.monotonic() >= deadline:
            break
        try:
            text_range = selection.GetElement(index)
            if not _plain_text_range(automation, root, text_range, window["pid"], control_types):
                continue
            if not any(
                text_range.CompareEndpoints(0, visible_range, 0) >= 0  # TextPatternRangeEndpoint_Start
                and text_range.CompareEndpoints(1, visible_range, 1) <= 0  # TextPatternRangeEndpoint_End
                for visible_range in proven_visible
            ):
                continue
            part = (text_range.GetText(remaining) or "").replace("\x00", "")[:remaining]
        except (COMError, OSError):
            continue
        if part:
            selected_parts.append(part)
            remaining -= len(part) + 1
    return "\n".join(visible_parts), "\n".join(selected_parts) or None


def _validate_ui_limits(max_nodes: int, max_depth: int, include_offscreen: bool = False) -> None:
    if type(max_nodes) is not int or type(max_depth) is not int or not 1 <= max_nodes <= 300 or not 0 <= max_depth <= 18:
        raise WindowsObservationError("invalid_ui_limit", "Use 1 to 300 UI nodes and a depth of 0 to 18.")
    if type(include_offscreen) is not bool:
        raise WindowsObservationError("invalid_ui_limit", "include_offscreen must be true or false.")


class WindowsObserver:
    def __init__(self, tesseract_path: Path | None = None) -> None:
        from .capture_worker import CaptureWorker

        self._tesseract = tesseract_path
        self._ocr_worker: OcrWorker | None = None
        self._template_worker = None
        self.capture_worker = CaptureWorker()
        self.full_access = False

    @staticmethod
    def local_control_console() -> int | None:
        # ConPTY returns a hidden message-only HWND. It cannot identify the
        # visible terminal surface and its tab can move during the instance.
        hwnd = _console_window()
        return hwnd if hwnd and _visible(hwnd) and _ancestor(hwnd, 2) == hwnd else None

    def close_ocr(self) -> None:
        if self._ocr_worker is not None:
            self._ocr_worker.close()

    def close_template_worker(self) -> None:
        if self._template_worker is not None:
            self._template_worker.close()

    def is_interactive(self) -> bool:
        if not _session_active() or _object_name(_window_station()) != "winsta0":
            return False
        desktop = _input_desktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not desktop:
            return False
        try:
            return _object_name(desktop) == _object_name(_thread_desktop(_thread_id())) == "default"
        finally:
            _close_desktop(desktop)

    def foreground_window(self) -> dict | None:
        return _read_window(_foreground()) if self.is_interactive() else None

    def list_windows(self) -> list[dict]:
        if not self.is_interactive():
            return []
        windows = []
        deadline = time.monotonic() + 1.0

        @_WINDOW_CALLBACK
        def collect(hwnd, _data):
            try:
                window = _eligible_window(hwnd)
                if window:
                    windows.append(window)
            except (OSError, WindowsObservationError):
                pass
            return len(windows) < 80 and time.monotonic() < deadline

        _enum_windows(collect, 0)
        return windows if self.is_interactive() else []

    def window_info(self, hwnd: int) -> dict | None:
        return _eligible_window(hwnd) if self.is_interactive() else None

    def application_image(self, window: dict) -> str | None:
        """Resolve an approved window's OS process image without exposing its path to MCP."""
        def identity(item: dict) -> tuple:
            return (*_window_identity(item), item["title"], item.get("owner_hwnd"))

        before = self.window_info(window["hwnd"])
        if before is None or identity(before) != identity(window) or not ordinary_user_process(before["pid"]):
            return None
        image, created = _read_process(before["pid"], full_path=True)
        if created != before["process_started"] or PureWindowsPath(image).name.casefold() != before["process"].casefold():
            return None
        after = self.window_info(window["hwnd"])
        return image if after and identity(before) == identity(after) else None

    def companion_browser(self, window: dict | None) -> BrowserIdentity | None:
        """Tie the executable path and unelevated process to this exact window."""
        if not window or window.get("process", "").casefold() not in BROWSER_IMAGES:
            return None
        image = self.application_image(window)
        if image is None:
            return None
        browser = companion_process_identity(window["pid"])
        if (browser is None or browser.started != window["process_started"]
                or browser.image != ntpath.normcase(ntpath.normpath(image))):
            return None
        return browser

    def application_identity(self, window: dict, *, fingerprint: bool = True) -> tuple[str, str] | None:
        image = self.application_image(window)
        if image is None:
            return None
        if self.full_access:
            # application_image has verified the OS token, image and process
            # creation time. Full access attaches to that running process.
            return image, str(window["process_started"]) if fingerprint else ""
        try:
            return observed_executable_identity(image, fingerprint=fingerprint)
        except (OSError, ValueError):
            return None

    def focus_window(self, hwnd: int, *, expected: dict | None = None) -> bool:
        before = self.window_info(hwnd)
        if before is None:
            return False
        identity = _window_identity(before)
        if expected is not None and _window_identity(expected) != identity:
            return False
        if before["minimized"] and not _show_window(hwnd, 9):  # SW_RESTORE
            return False
        if _foreground() != hwnd:
            _set_foreground(hwnd)
        deadline = time.monotonic() + 0.45
        while time.monotonic() < deadline:
            active = self.foreground_window()
            if active and _window_identity(active) == identity:
                return True
            time.sleep(0.025)
        return False

    def window_at(self, x: int, y: int) -> dict | None:
        if not self.is_interactive():
            return None
        with _physical_coordinates():
            child = _window_from_point(_point(x, y))
            return _read_window(_ancestor(child, 2)) if child else None  # GA_ROOT

    def point_matches(self, hwnd: int, x: int, y: int, runtime_id: list[int]) -> bool:
        if not runtime_id:
            return False
        try:
            before = self._target(hwnd)
            if self.window_at(x, y) != before:
                return False
            with _automation() as automation:
                matched = self._point_matches_ui(automation, before, x, y, tuple(runtime_id))
                del automation
            return matched and self._target(hwnd) == before and self.window_at(x, y) == before
        except (COMError, OSError, ImportError, WindowsObservationError):
            return False

    @timed("uia_ms")
    def elements_at_point(self, hwnd: int, x: int, y: int) -> list[dict]:
        """Return the bounded UIA ancestry at one point without reading control values."""
        try:
            before = self._target(hwnd)
            if self.window_at(x, y) != before:
                return []
            with _automation() as automation:
                from comtypes.gen import UIAutomationClient as uia

                root = automation.ElementFromHandle(hwnd)
                element = automation.ElementFromPoint(uia.tagPOINT(x, y))
                walker = automation.RawViewWalker
                elements = []
                reached_root = False
                for depth in range(16):
                    if not element or element.CurrentProcessId != before["pid"]:
                        break
                    elements.append(_element_data(element, depth))
                    if automation.CompareElements(element, root):
                        reached_root = True
                        break
                    element = walker.GetParentElement(element)
                del element, root, automation
            if not reached_root or self._target(hwnd) != before or self.window_at(x, y) != before:
                return []
            return elements
        except (COMError, OSError, ImportError, WindowsObservationError):
            return []

    @staticmethod
    def _point_matches_ui(automation, window: dict, x: int, y: int, runtime_id: tuple[int, ...]) -> bool:
        from comtypes.gen import UIAutomationClient as uia

        root = automation.ElementFromHandle(window["hwnd"])
        element = automation.ElementFromPoint(uia.tagPOINT(x, y))
        walker = automation.RawViewWalker
        matched = False
        deadline = time.monotonic() + 2.0
        for _ in range(16):
            if not element or time.monotonic() >= deadline:
                return False
            if element.CurrentProcessId != window["pid"] or element.CurrentIsPassword:
                return False
            if tuple(element.GetRuntimeId() or ()) == runtime_id:
                matched = True
            if automation.CompareElements(element, root):
                return matched
            element = walker.GetParentElement(element)
        return False

    def screen_state(self, *, include_dpi: bool = False) -> dict:
        interactive = self.is_interactive()
        displays = _displays(include_dpi=True) if interactive and include_dpi else _displays() if interactive else []
        virtual_rect = None
        if displays:
            virtual_rect = [
                min(display["rect"][0] for display in displays), min(display["rect"][1] for display in displays),
                max(display["rect"][2] for display in displays), max(display["rect"][3] for display in displays),
            ]
        return {"interactive": interactive, "displays": displays, "virtual_rect": virtual_rect}

    def _target(self, hwnd: int) -> dict:
        window = self.foreground_window()
        if not window or window["hwnd"] != hwnd:
            raise WindowsObservationError("foreground_changed", "The requested window is no longer in the foreground.")
        if not window["process_started"] or not window["process"]:
            raise WindowsObservationError("window_unavailable", "The target window identity could not be verified.")
        if window["process"].casefold() in _SENSITIVE_PROCESSES:
            raise WindowsObservationError("sensitive_window", "Observation is blocked for this Windows system dialog.")
        return window

    def _request_foreground_read(
        self, operation: str, hwnd: int, max_nodes: int, max_depth: int, include_offscreen: bool, cancelled,
    ) -> dict:
        _validate_ui_limits(max_nodes, max_depth, include_offscreen)
        before = self._target(hwnd)
        try:
            state = request_background(
                operation, {"window": before, "max_nodes": max_nodes, "max_depth": max_depth,
                            "include_offscreen": include_offscreen}, cancelled,
            )
        except BackgroundError as error:
            if error.code == "background_timeout":
                raise WindowsObservationError(
                    "uia_timeout", "The accessibility provider timed out. Use observe_screen for a visual update.",
                ) from None
            if error.code in {"background_start", "background_provider", "background_response"}:
                raise WindowsObservationError(
                    "uia_unavailable", "The accessibility provider did not return usable data. Use observe_screen.",
                ) from None
            raise WindowsObservationError(error.code, str(error)) from None
        if self._target(hwnd) != before:
            raise WindowsObservationError("window_changed", "The target window changed while it was inspected.")
        return state

    @timed("uia_ms")
    def inspect_ui(
        self, hwnd: int, max_nodes: int = 100, max_depth: int = 8, *, include_offscreen: bool = False, cancelled=None,
    ) -> dict:
        return self._request_foreground_read("foreground_inspect", hwnd, max_nodes, max_depth, include_offscreen, cancelled)

    def fixture_viewport(self, hwnd: int, title: str, *, cancelled=None) -> tuple:
        """Require one visible top-level document matching the paired tab."""
        state = self.inspect_ui(hwnd, max_nodes=120, max_depth=12, cancelled=cancelled)
        elements = state["elements"]
        documents = []
        for item in elements:
            if item["control_type"] != "Document" or item.get("offscreen"):
                continue
            parent = item.get("parent_index")
            while parent is not None and elements[parent]["control_type"] != "Document":
                parent = elements[parent].get("parent_index")
            if parent is None:
                documents.append(item)
        if (len(documents) != 1 or documents[0].get("name") != title
                or not documents[0].get("rect")):
            raise WindowsObservationError("viewport_unverified", "The fixture viewport is not unique.")
        return tuple(documents[0]["rect"])

    def _inspect_ui_native(self, hwnd: int, max_nodes: int, max_depth: int, *, include_offscreen: bool = False) -> dict:
        _validate_ui_limits(max_nodes, max_depth, include_offscreen)
        before = self._target(hwnd)
        try:
            with _automation() as automation:
                root = automation.ElementFromHandle(hwnd)
                result, _ = self._walk_ui(
                    automation, root, before["pid"], max_nodes, max_depth, include_offscreen=include_offscreen,
                )
                del root
                del automation
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError("uia_unavailable", "Windows UI Automation could not inspect the target window.") from error
        if self._target(hwnd) != before:
            raise WindowsObservationError("window_changed", "The target window changed while it was inspected.")
        return result

    @staticmethod
    def _walk_ui(
        automation, root, pid: int, max_nodes: int, max_depth: int, documents=None, *, include_offscreen: bool = False,
    ) -> tuple[dict, bool]:
        walker = automation.ControlViewWalker
        pending = deque([(root, 0, None)])
        elements = []
        visited = 0
        truncated = False
        contains_password = False
        end = time.monotonic() + 3.0
        while pending and visited < max_nodes and time.monotonic() < end:
            current, depth, parent_index = pending.popleft()
            if not current:
                continue
            visited += 1
            try:
                if depth:
                    sibling = walker.GetNextSiblingElement(current)
                    if sibling:
                        pending.appendleft((sibling, depth, parent_index))
                if current.CurrentProcessId != pid:
                    truncated = True
                    continue
                if not include_offscreen and current.CurrentIsOffscreen:
                    # Keep the structural depth and nearest emitted ancestor. Some
                    # providers report invisible containers with visible descendants.
                    protected = bool(current.CurrentIsPassword)
                    child_parent = parent_index
                else:
                    element = _element_data(current, depth, offscreen=None if include_offscreen else False)
                    if element["pid"] != pid:
                        truncated = True
                        continue
                    child_parent = len(elements)
                    element["index"] = child_parent
                    element["parent_index"] = parent_index
                    elements.append(element)
                    protected = element["password"]
                    if (documents is not None and not documents and not protected
                            and element["control_type"] == "Document" and not element["offscreen"]):
                        documents.append(current)
                if protected:
                    contains_password = True
                    continue
                first_child = walker.GetFirstChildElement(current)
                if first_child and depth < max_depth:
                    pending.append((first_child, depth + 1, child_parent))
                elif first_child:
                    truncated = True
            except COMError:
                truncated = True
        return {"elements": elements, "truncated": truncated or bool(pending)}, contains_password

    @timed("uia_ms")
    def inspect_state(
        self, hwnd: int, max_nodes: int = 120, max_depth: int = 12, *, include_offscreen: bool = False, cancelled=None,
    ) -> dict:
        return self._request_foreground_read("foreground_state", hwnd, max_nodes, max_depth, include_offscreen, cancelled)

    def _inspect_state_native(self, hwnd: int, max_nodes: int, max_depth: int, *, include_offscreen: bool = False) -> dict:
        _validate_ui_limits(max_nodes, max_depth, include_offscreen)
        before = self._target(hwnd)
        try:
            with _automation() as automation:
                result = self._inspect_state_ui(automation, before, max_nodes, max_depth, include_offscreen=include_offscreen)
                del automation
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError("uia_unavailable", "Windows UI Automation could not inspect the target window.") from error
        if self._target(hwnd) != before:
            raise WindowsObservationError("window_changed", "The target window changed while it was inspected.")
        return result

    def _inspect_state_ui(
        self, automation, window: dict, max_nodes: int, max_depth: int, *, include_offscreen: bool = False,
    ) -> dict:
        root = automation.ElementFromHandle(window["hwnd"])
        focused = _scoped_focus(automation, root, window["pid"])
        focus = _focus_metadata(focused, window)
        documents = []
        tree, contains_password = self._walk_ui(
            automation, root, window["pid"], max_nodes, max_depth, documents, include_offscreen=include_offscreen,
        )
        text, selected = None, None
        if focus and not focus["password"] and not contains_password and not tree["truncated"]:
            providers = [focused, *documents]
            for provider in providers:
                try:
                    text, selected = _provider_text(automation, root, provider, window)
                    if text is not None:
                        break
                except (COMError, OSError):
                    continue
        after_focus = _scoped_focus(automation, root, window["pid"])
        if focused and (
            not after_focus or not automation.CompareElements(focused, after_focus) or after_focus.CurrentIsPassword
        ):
            text, selected = None, None
            focus = _focus_metadata(after_focus, window)
        if focus and focus["offscreen"] and not include_offscreen:
            focus = None
        return {**tree, "focused_element": focus, "document_text": text, "selected_text": selected}

    @timed("uia_ms")
    def find_exact(
        self, hwnd: int, name: str | None, automation_id: str | None, *, top_level_only: bool = False,
        control_type: str | None = None,
    ) -> dict:
        if not name and not automation_id and control_type is None:
            raise WindowsObservationError("invalid_ui_selector", "Supply an exact UIA name, automation ID, or control type.")
        before = self._target(hwnd)
        try:
            with _automation() as automation:
                result = self._find_exact_ui(automation, before, name, automation_id, top_level_only=top_level_only,
                                             control_type=control_type)
                del automation
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError("uia_unavailable", "Windows UI Automation could not search the target window.") from error
        if self._target(hwnd) != before:
            raise WindowsObservationError("window_changed", "The target window changed while it was searched.")
        return result

    @staticmethod
    def _find_exact_ui(
        automation, window: dict, name: str | None, automation_id: str | None, *, top_level_only: bool = False,
        control_type: str | None = None,
    ) -> dict:
        from comtypes.gen import UIAutomationClient as uia

        root = automation.ElementFromHandle(window["hwnd"])
        if top_level_only and (
            not root or root.CurrentNativeWindowHandle != window["hwnd"] or root.CurrentProcessId != window["pid"]
            or root.CurrentIsPassword
        ):
            raise WindowsObservationError("uia_unavailable", "Windows could not verify the approved UI Automation root.")
        criteria = [
            (uia.UIA_IsEnabledPropertyId, True), (uia.UIA_IsOffscreenPropertyId, False),
            (uia.UIA_IsPasswordPropertyId, False),
        ]
        if name:
            criteria.append((uia.UIA_NamePropertyId, name))
        if automation_id:
            criteria.append((uia.UIA_AutomationIdPropertyId, automation_id))
        if control_type is not None:
            native_type = next((key for key, label in _UIA_TYPES.items() if label == control_type), None)
            if native_type is None:
                raise WindowsObservationError("invalid_ui_selector", "Supply a UIA control_type from the window observation.")
            criteria.append((uia.UIA_ControlTypePropertyId, native_type))
        condition = automation.CreateTrueCondition()
        for property_id, value in criteria:
            condition = automation.CreateAndCondition(condition, automation.CreatePropertyCondition(property_id, value))
        found = root.FindAll(uia.TreeScope_Subtree, condition)
        size = found.Length if found else 0
        elements = []
        truncated = size > 16
        deadline = time.monotonic() + 1.2
        for index in range(min(size, 16)):
            if time.monotonic() >= deadline:
                truncated = True
                break
            current = found.GetElement(index)
            scope = _in_window(
                automation, root, current, window["pid"], top_level_hwnd=window["hwnd"] if top_level_only else None,
            )
            if scope is None:
                truncated = True
            if scope:
                element = _element_data(current, 0)
                if (
                    (not name or element["name"] == name) and (not automation_id or element["automation_id"] == automation_id)
                    and (control_type is None or element["control_type"] == control_type)
                    and element["enabled"] and not element["offscreen"] and not element["password"]
                ):
                    elements.append(element)
        return {"elements": elements, "truncated": truncated}

    @timed("uia_ms")
    def focused_element(self, hwnd: int, *, include_value_state: bool = False, readback: bool = False) -> dict | None:
        before = self._target(hwnd)
        try:
            with _automation() as automation:
                root = automation.ElementFromHandle(hwnd)
                focused = _scoped_focus(automation, root, before["pid"])
                result = _focus_metadata(focused, before)
                if (include_value_state or readback) and result and result.get("editable") and not result.get("password"):
                    from comtypes.gen import UIAutomationClient as uia

                    if focused.GetCurrentPropertyValue(uia.UIA_IsValuePatternAvailablePropertyId):
                        pattern = focused.GetCurrentPattern(uia.UIA_ValuePatternId)
                        if pattern:
                            value = pattern.QueryInterface(uia.IUIAutomationValuePattern).CurrentValue or ""
                            result["has_value"] = bool(value)
                            if readback and len(value) <= 8192:
                                result["readback"] = value
                    if readback and "readback" not in result and result.get("control_type") == "Document":
                        value, _ = _provider_text(automation, root, focused, before)
                        if value is not None:
                            result["readback"] = value
                del root, focused, automation
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError("uia_unavailable", "Windows UI Automation could not inspect keyboard focus.") from error
        if self._target(hwnd) != before:
            raise WindowsObservationError("window_changed", "The target window changed while keyboard focus was inspected.")
        return result

    def focused_chrome_address(self, hwnd: int) -> tuple[dict, str] | None:
        window = self._target(hwnd)
        if window["process"].lower() != "chrome.exe":
            return None
        try:
            with _automation() as automation:
                result = self._chrome_address_ui(automation, window)
                del automation
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError("uia_unavailable", "Windows UI Automation could not verify Chrome's address bar.") from error
        if self._target(hwnd) != window:
            raise WindowsObservationError("window_changed", "Chrome changed while its address bar was inspected.")
        return result

    def chrome_address_bar_available(self, hwnd: int) -> bool:
        """Check that this Chrome window has its own toolbar omnibox, focused or not."""
        window = self._target(hwnd)
        if window["process"].lower() != "chrome.exe":
            return False
        try:
            with _automation() as automation:
                result = self._chrome_address_ui(automation, window, require_focus=False)
                del automation
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError(
                "uia_unavailable", "Windows UI Automation could not inspect Chrome's address bar."
            ) from error
        if self._target(hwnd) != window:
            raise WindowsObservationError("window_changed", "Chrome changed while its address bar was inspected.")
        return result is not None

    @staticmethod
    def _chrome_address_ui(automation, window: dict, *, require_focus: bool = True) -> tuple[dict, str] | None:
        from comtypes.gen import UIAutomationClient as uia

        root = automation.ElementFromHandle(window["hwnd"])
        if require_focus:
            focused = _scoped_focus(automation, root, window["pid"])
            elements = [focused] if focused else []
        else:
            condition = automation.CreatePropertyCondition(uia.UIA_AutomationIdPropertyId, "view_1012")
            found = root.FindAll(uia.TreeScope_Subtree, condition)
            elements = [found.GetElement(index) for index in range(min(found.Length if found else 0, 8))]
        matches = []
        walker = automation.RawViewWalker
        for element in elements:
            if (not element or element.CurrentProcessId != window["pid"]
                    or element.CurrentAutomationId != "view_1012"):
                continue
            data = _element_data(element, 0)
            if (data["control_type"] != "Edit" or not data["runtime_id"]
                    or not _editable(element, data, require_focus=require_focus)):
                continue
            parent = walker.GetParentElement(element)
            in_toolbar = False
            for _ in range(32):
                if not parent or parent.CurrentControlType == uia.UIA_DocumentControlTypeId:
                    break
                if automation.CompareElements(parent, root):
                    break
                if parent.CurrentControlType == uia.UIA_ToolBarControlTypeId and parent.CurrentAutomationId == "view_1000":
                    in_toolbar = True
                parent = walker.GetParentElement(parent)
            else:
                continue
            if not in_toolbar:
                continue
            pattern = element.GetCurrentPattern(uia.UIA_ValuePatternId)
            if pattern:
                value = pattern.QueryInterface(uia.IUIAutomationValuePattern).CurrentValue or ""
                matches.append((data, value))
        return matches[0] if len(matches) == 1 else None

    def focus_element(self, hwnd: int, runtime_id: list[int]) -> bool:
        if not 1 <= len(runtime_id) <= 32 or any(
            type(value) is not int or not -(1 << 31) <= value < (1 << 31) for value in runtime_id
        ):
            return False
        try:
            before = self._target(hwnd)
            with _automation() as automation:
                focused = self._focus_element_ui(automation, before, tuple(runtime_id))
                del automation
            return focused and self._target(hwnd) == before
        except (COMError, OSError, ImportError, WindowsObservationError):
            return False

    def _focus_element_ui(self, automation, window: dict, runtime_id: tuple[int, ...]) -> bool:
        from comtypes.gen import UIAutomationClient as uia

        hwnd, pid = window["hwnd"], window["pid"]
        root = automation.ElementFromHandle(hwnd)
        condition = automation.CreatePropertyCondition(uia.UIA_RuntimeIdPropertyId, array("i", runtime_id))
        matches = root.FindAll(uia.TreeScope_Subtree, condition)
        if not matches or matches.Length != 1:
            return False
        element = matches.GetElement(0)
        if (
            not _in_window(automation, root, element, pid)
            or tuple(element.GetRuntimeId() or ()) != runtime_id
            or not element.CurrentIsEnabled
            or element.CurrentIsOffscreen
            or element.CurrentIsPassword
            or not element.CurrentIsKeyboardFocusable
            or self._target(hwnd) != window
        ):
            return False
        element.SetFocus()
        focused = _scoped_focus(automation, root, pid)
        return bool(
            focused and not focused.CurrentIsPassword and focused.CurrentHasKeyboardFocus
            and not focused.CurrentIsOffscreen and focused.CurrentIsEnabled
            and tuple(focused.GetRuntimeId() or ()) == runtime_id
            and automation.CompareElements(element, focused)
        )

    @staticmethod
    def _password_focused() -> bool:
        try:
            with _automation() as automation:
                focused = automation.GetFocusedElement()
                protected = bool(focused and focused.CurrentIsPassword)
                del focused, automation
                return protected
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError("uia_unavailable", "The target window could not be checked for a protected field.") from error

    def reject_protected_focus(self, hwnd: int) -> None:
        before = self._target(hwnd)
        if self._password_focused():
            raise WindowsObservationError("sensitive_window", "Control is blocked while a protected field has focus.")
        if self._target(hwnd) != before:
            raise WindowsObservationError("window_changed", "The target window changed while checking protected focus.")

    @timed("capture_ms")
    def screenshot(self, hwnd: int) -> tuple[bytes, dict]:
        from .capture_worker import wgc_available

        window = self._target(hwnd)
        use_wgc = wgc_available()
        png, metadata = self.capture_worker.capture(window, wgc=use_wgc, client_only=use_wgc)
        if self._target(hwnd) != window:
            raise WindowsObservationError("window_changed", "The target window changed while it was captured.")
        return png, metadata

    @timed("capture_ms")
    def screenshot_background(self, hwnd: int) -> tuple[bytes, dict]:
        from .capture_worker import wgc_available

        if not wgc_available():
            raise WindowsObservationError(
                "capture_unavailable", "Windows Graphics Capture is unavailable. Focus this window for observe_screen.",
            )
        window = self._capture_target(hwnd)
        png, metadata = self.capture_worker.capture(window, wgc=True)
        if self._capture_target(hwnd) != window:
            raise WindowsObservationError("window_changed", "The target window changed while it was captured.")
        return png, metadata

    def _capture_target(self, hwnd: int) -> dict:
        window = self.window_info(hwnd)
        if not window:
            raise WindowsObservationError("window_unavailable", "The requested window is unavailable.")
        if window.get("minimized"):
            raise WindowsObservationError("window_minimized", "Restore the window before capturing it.")
        return window

    @staticmethod
    def _verify_display_affinity(hwnd: int) -> None:
        affinity = _dword()
        if _display_affinity(hwnd, ctypes.byref(affinity)) and affinity.value:
            raise WindowsObservationError("sensitive_window", "Windows prohibits capturing this window.")

    def _verify_wgc_protection(self, window: dict, *, foreground: bool = False) -> None:
        hwnd = window["hwnd"]
        target = self._target if foreground else self._capture_target
        if target(hwnd) != window:
            raise WindowsObservationError("window_changed", "The target window changed before its capture could be checked.")
        self._verify_display_affinity(hwnd)
        try:
            with _automation() as automation:
                from comtypes.gen import UIAutomationClient as uia

                if foreground:
                    focused = automation.GetFocusedElement()
                    if focused and focused.CurrentIsPassword:
                        raise WindowsObservationError("sensitive_window", "Observation is blocked while a protected field has focus.")
                root = automation.ElementFromHandle(hwnd)
                if not root or root.CurrentProcessId != window["pid"]:
                    raise WindowsObservationError("uia_unavailable", "The capture target could not be checked for a protected field.")
                password = automation.CreatePropertyCondition(uia.UIA_IsPasswordPropertyId, True)
                visible = automation.CreatePropertyCondition(uia.UIA_IsOffscreenPropertyId, False)
                condition = automation.CreateAndCondition(password, visible)
                protected = root.FindFirst(uia.TreeScope_Subtree, condition)
                if protected:
                    raise WindowsObservationError("sensitive_window", "The target window contains a visible protected field.")
        except (COMError, OSError, ImportError) as error:
            raise WindowsObservationError("uia_unavailable", "The capture target could not be checked for a protected field.") from error

    @staticmethod
    def _wgc_metadata(
        window: dict, size: tuple[int, int], original_size: tuple[int, int], *,
        frame_rect: list[int] | None, client_rect: list[int] | None = None,
    ) -> dict:
        hwnd = window["hwnd"]
        metadata = {
            "hwnd": hwnd, "scope": "window_client" if client_rect is not None else "window_frame",
            "backend": "windows_graphics_capture", "dpi": window["dpi"],
            "width": size[0], "height": size[1], "original_width": original_size[0],
            "original_height": original_size[1], "captured_at": datetime.now(timezone.utc).isoformat(),
        }
        if frame_rect is not None:
            metadata["window_visible_rect"] = frame_rect
        if client_rect is not None:
            metadata["client_rect"] = client_rect
        bounds = client_rect if client_rect is not None else frame_rect
        if bounds is not None and original_size == (bounds[2] - bounds[0], bounds[3] - bounds[1]):
            metadata["rect"] = bounds
            metadata["pixel_to_screen_scale"] = [original_size[0] / size[0], original_size[1] / size[1]]
        return metadata

    def _screenshot_native(self, hwnd: int, *, expected: dict | None = None) -> tuple[bytes, dict]:
        before = self._target(hwnd)
        if expected is not None and before != expected:
            raise WindowsObservationError("window_changed", "The approved window changed before capture.")
        self._verify_display_affinity(hwnd)
        if self._password_focused():
            raise WindowsObservationError("sensitive_window", "Observation is blocked while a protected field has focus.")
        bounds = _client_bounds(hwnd)
        width, height = bounds[2] - bounds[0], bounds[3] - bounds[1]
        if min(width, height) <= 0 or width * height > 40_000_000:
            raise WindowsObservationError("capture_size", "The window has an unsupported capture size.")
        try:
            with ImageGrab.grab(window=hwnd) as screenshot:
                original_size = screenshot.size
                if not screenshot.getbbox():
                    raise WindowsObservationError("capture_blank", "Windows returned a blank target window capture.")
                screenshot.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
                encoded = BytesIO()
                screenshot.save(encoded, format="PNG", compress_level=3)
                size = screenshot.size
        except OSError as error:
            raise WindowsObservationError("capture_failed", "Windows could not capture the target window.") from error
        if self._target(hwnd) != before or _client_bounds(hwnd) != bounds or self._password_focused():
            raise WindowsObservationError("window_changed", "The target window changed while it was captured.")
        return encoded.getvalue(), {
            "hwnd": hwnd, "scope": "window_client", "backend": "pillow", "rect": bounds, "dpi": before["dpi"],
            "client_rect": bounds, "window_visible_rect": before.get("window_visible_rect", before["rect"]),
            "width": size[0], "height": size[1], "original_width": original_size[0],
            "original_height": original_size[1], "captured_at": datetime.now(timezone.utc).isoformat(),
            # DPI-unaware programs can render a complete logical image which Windows scales on screen.
            "pixel_to_screen_scale": [width / size[0], height / size[1]],
        }

    def ocr_window(self, hwnd: int, language: str = "eng", *, region: list[int] | None = None, cancelled=None) -> dict:
        before = self._target(hwnd)
        start = time.perf_counter()
        image, meta = self.screenshot(hwnd)
        captured = time.perf_counter()
        result = self.ocr_image(image, meta, language, region=region, cancelled=cancelled)
        recognized = time.perf_counter()
        if self._target(hwnd) != before or _client_bounds(hwnd) != meta["rect"] or self._password_focused():
            raise WindowsObservationError("window_changed", "The target window changed while OCR ran.")
        return {**result, "capture": meta, "capture_ms": round((captured - start) * 1000, 2),
                "recognition_ms": round((recognized - captured) * 1000, 2)}

    @timed("ocr_ms")
    def ocr_image(
        self, image: bytes, meta: dict, language: str = "eng", *, region: list[int] | None = None, cancelled=None,
    ) -> dict:
        """Recognize text from the exact captured PNG, without taking another screenshot."""
        engine = self._tesseract
        if re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+){0,2}", language) is None or len(language) > 48:
            raise WindowsObservationError("invalid_ocr_language", "Supply up to three OCR language identifiers.")
        if region is not None:
            try:
                image = self._crop_ocr_image(image, meta, region)
            except WindowsObservationError as error:
                raise WindowsObservationError(error.code, str(error), ocr_stage="preprocess") from error
        screen_rect = meta.get("rect")
        scale = meta.get("pixel_to_screen_scale")
        has_screen_coordinates = screen_rect is not None and scale is not None and meta.get("input_ready", True)
        geometry = meta if has_screen_coordinates else {
            "rect": [0, 0, meta["width"], meta["height"]], "pixel_to_screen_scale": [1, 1],
        }
        if region is not None:
            geometry = {**geometry, "region": region}
        coverage = {}
        backend = "tesseract"
        try:
            if engine is None:
                from .winrt_ocr import recognize

                recognized = recognize(image, local_region=region is not None, cancelled=cancelled)
                if recognized is None:
                    backend = "rapidocr"
                    if self._ocr_worker is None:
                        self._ocr_worker = OcrWorker()
                    recognized = self._ocr_worker.recognize(image, cancelled=cancelled)
                else:
                    backend = "winrt"
                words = [self._ocr_word(text, score, rect, geometry) for text, score, rect in recognized["words"]]
                coverage = {key: recognized[key] for key in ("truncated", "detected_lines", "recognized_lines",
                                                            "language", "scale") if key in recognized}
            else:
                words = self._ocr_words(self._run_tesseract(engine, language, image), geometry)
        except OcrWorkerError as error:
            raise WindowsObservationError(error.code, str(error)) from error
        except TimeoutError as error:
            raise WindowsObservationError("ocr_timeout", "Windows OCR timed out.") from error
        except InterruptedError as error:
            raise WindowsObservationError("operation_cancelled", "Windows OCR was interrupted.") from error
        except OSError as error:
            raise WindowsObservationError("ocr_failed", "Windows OCR could not process the capture.") from error
        except (TypeError, ValueError, KeyError) as error:
            raise WindowsObservationError("ocr_failed", "The local OCR engine returned invalid data.") from error
        return {
            "words": words, "engine": backend,
            "coordinate_space": "screen_physical_pixels" if has_screen_coordinates else "image_pixels",
            **({"image_region": region} if region is not None else {}),
            **coverage,
        }

    def match_template(
        self, image: bytes, meta: dict, template_bytes: bytes, *,
        threshold: float = 0.80, scales: list[float] | None = None, cancelled=None,
    ) -> dict:
        """Run pure .NET two-stage NCC template matching on the authorized window capture."""
        from .template_match import TemplateMatchError, TemplateMatcherWorker, map_match_coordinates

        if self._template_worker is None:
            self._template_worker = TemplateMatcherWorker()
        try:
            raw = self._template_worker.match(
                image, template_bytes, threshold=threshold, scales=scales, cancelled=cancelled,
            )
        except TemplateMatchError as error:
            raise WindowsObservationError(error.code, str(error)) from error
        except OSError as error:
            raise WindowsObservationError("template_match_failed", "The local template matcher could not run.") from error
        return map_match_coordinates(raw, meta)

    @staticmethod
    def _run_tesseract(engine: Path, language: str, image: bytes) -> bytes:
        if not engine.is_absolute() or not engine.is_file() or engine.suffix.casefold() != ".exe":
            raise WindowsObservationError("ocr_unavailable", "The configured Tesseract executable is unavailable.")
        try:
            with subprocess.Popen(
                [str(engine), "stdin", "stdout", "-l", language, "tsv"], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
            ) as process:
                guard_worker(process)
                try:
                    output, _ = process.communicate(input=image, timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise
        except subprocess.TimeoutExpired as error:
            raise WindowsObservationError("ocr_timeout", "Local OCR timed out.") from error
        except OSError as error:
            raise WindowsObservationError("ocr_failed", "Windows could not launch the local OCR engine.") from error
        if process.returncode:
            raise WindowsObservationError("ocr_failed", "Local OCR could not process the target window.")
        return output

    @staticmethod
    def _crop_ocr_image(image: bytes, meta: dict, region: list[int]) -> bytes:
        width, height = meta["width"], meta["height"]
        left, top, right, bottom = region
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            raise WindowsObservationError("invalid_ocr_region", "The OCR region must be nonempty and inside the PNG.")
        try:
            with Image.open(BytesIO(image)) as frame:
                if frame.size != (width, height):
                    raise WindowsObservationError("ocr_failed", "The PNG size did not match the recorded window capture.")
                with frame.crop((left, top, right, bottom)) as cropped:
                    target = BytesIO()
                    cropped.save(target, "PNG", compress_level=1)
                    return target.getvalue()
        except OSError as error:
            raise WindowsObservationError("ocr_failed", "The captured PNG could not be cropped for OCR.") from error

    @staticmethod
    def _ocr_words(tsv: bytes, meta: dict) -> list[dict]:
        words = []
        for row in csv.DictReader(StringIO(tsv.decode("utf-8", errors="replace")), delimiter="\t", quoting=csv.QUOTE_NONE):
            if row.get("level") != "5" or not row.get("text"):
                continue
            left, top, width, height = (int(row[key]) for key in ("left", "top", "width", "height"))
            words.append(WindowsObserver._ocr_word(
                row["text"], float(row["conf"]) / 100, [left, top, left + width, top + height], meta,
            ))
            if len(words) == 150:
                break
        return words

    @staticmethod
    def _ocr_word(text: str, confidence: float | None, rect: list[int | float], meta: dict) -> dict:
        left, top, right, bottom = rect
        if region := meta.get("region"):
            rx0, ry0, rx1, ry1 = region
            left, right = (max(rx0, min(rx1, rx0 + value)) for value in (left, right))
            top, bottom = (max(ry0, min(ry1, ry0 + value)) for value in (top, bottom))
        x0, y0, x1, y1 = meta["rect"]
        scale_x, scale_y = meta["pixel_to_screen_scale"]
        return {
            "text": text[:160], "confidence": round(confidence, 3) if confidence is not None else None,
            "rect": [
                max(x0, min(x1, x0 + round(left * scale_x))), max(y0, min(y1, y0 + round(top * scale_y))),
                max(x0, min(x1, x0 + round(right * scale_x))), max(y0, min(y1, y0 + round(bottom * scale_y))),
            ],
        }
