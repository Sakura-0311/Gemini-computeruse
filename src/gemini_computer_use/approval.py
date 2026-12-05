"""Interactive Windows approval and an independent, local stop shortcut."""

import ctypes
from ctypes import wintypes
import logging
import math
import os
import struct
import threading
import time
import unicodedata
from collections.abc import Callable
from typing import Literal

from . import SERVER_NAME


STOP_HOTKEY_LABEL = "Ctrl+Alt+F11"
FULL_ACCESS_STOP_HOTKEY_LABEL = "Esc"
_LOGGER = logging.getLogger(__name__)
_DIALOG_TITLE = f"{SERVER_NAME} — 本机授权"
_APPROVE = 100
_CANCEL = 2
_COUNTDOWN = 101
_REMEMBER = 103
_TIMER = 1
_HOTKEY_ID = 1
_WM_QUIT = 0x0012
_WM_HOTKEY = 0x0312
_WM_INITDIALOG = 0x0110
_WM_ACTIVATE = 0x0006
_WM_CLOSE = 0x0010
_WM_COMMAND = 0x0111
_WM_TIMER = 0x0113
_WS_CHILD = 0x40000000
_WS_VISIBLE = 0x10000000
_WS_TABSTOP = 0x00010000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_APPWINDOW = 0x00040000

ApplicationApproval = Literal["deny", "once", "remember"]


def confirm(action: str, target: str, details: str, risk: str, timeout_seconds: int = 25,
            cancelled: Callable[[], bool] | None = None) -> bool:
    """Ask on the current Windows desktop for exactly one action.

    The caller serializes control actions and checks the original target again
    before acting. Supply only display-safe details, without credentials.
    """
    return _request_approval(action, target, details, risk, timeout_seconds, cancelled) == _APPROVE


def confirm_application(
    action: str, target: str, details: str, risk: str, timeout_seconds: int = 25,
    cancelled: Callable[[], bool] | None = None, *, allow_remember: bool = True,
) -> ApplicationApproval:
    """Ask locally whether to allow this application now or remember its identity."""
    result = _request_approval(action, target, details, risk, timeout_seconds, cancelled,
                               application=True, allow_remember=allow_remember)
    if result == _APPROVE:
        return "once"
    if result == _REMEMBER and allow_remember:
        return "remember"
    return "deny"


def _request_approval(
    action: str, target: str, details: str, risk: str, timeout_seconds: int,
    cancelled: Callable[[], bool] | None, *, application: bool = False, allow_remember: bool = False,
) -> int:
    if os.name != "nt" or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 60:
        return _CANCEL
    try:
        summary = "\r\n\r\n".join((
            f"请求来源　{SERVER_NAME}",
            f"风险级别　{_display_value(risk, 24)}",
            f"操作　{_display_value(action, 120)}",
            f"目标　{_display_value(target, 512)}",
            f"影响及参数　{_display_value(details, 2048)}",
        ))
        deadline = time.monotonic() + timeout_seconds
        result = _show_confirmation(summary, deadline, cancelled, application=application, allow_remember=allow_remember)
        if time.monotonic() < deadline and (cancelled is None or not cancelled()):
            return result
    except Exception:
        _LOGGER.warning("Local Windows approval could not be displayed or validated")
    return _CANCEL


def _display_value(value: str, max_length: int) -> str:
    if not isinstance(value, str) or len(value) > max_length or not value.strip():
        raise ValueError("invalid approval field")
    # Display control, bidi, and whitespace characters such as a newline as
    # escapes so a parameter cannot add a line that looks like a prompt label.
    return "".join(
        char if (char == " " or unicodedata.category(char)[0] not in "CZ") else f"[U+{ord(char):04X}]"
        for char in value
    )


def _control_template(style: int, bounds: tuple[int, int, int, int], control_id: int,
                      window_class: int, title: str = "") -> bytes:
    return (
        struct.pack("<IIhhhhH", style | _WS_CHILD | _WS_VISIBLE, 0, *bounds, control_id)
        + struct.pack("<HH", 0xFFFF, window_class)
        + title.encode("utf-16-le") + b"\0\0"
        + b"\0\0"
    )


def _dialog_template(summary: str, *, application: bool = False, allow_remember: bool = False) -> bytes:
    # DLGTEMPLATE uses a variable UTF-16 header and DWORD-aligned controls.
    # Put Cancel first among the tab stops so Enter initially denies the request.
    approve_text = "本次允许" if application else "批准此次操作"
    if allow_remember:
        buttons = (
            _control_template(_WS_TABSTOP | 0x00000001, (75, 167, 65, 18), _CANCEL, 0x0080, "拒绝"),
            _control_template(_WS_TABSTOP, (145, 167, 63, 18), _APPROVE, 0x0080, approve_text),
            _control_template(_WS_TABSTOP, (213, 167, 80, 18), _REMEMBER, 0x0080, "始终允许此应用"),
        )
    else:
        buttons = (
            _control_template(_WS_TABSTOP | 0x00000001, (155, 167, 65, 18), _CANCEL, 0x0080, "拒绝"),
            _control_template(_WS_TABSTOP, (225, 167, 68, 18), _APPROVE, 0x0080, approve_text),
        )
    controls = (
        _control_template(0, (10, 8, 283, 11), _COUNTDOWN, 0x0082),
        *buttons,
        _control_template(
            _WS_TABSTOP | 0x00800000 | 0x00200000 | 0x00000844,
            (10, 23, 283, 135), 102, 0x0081, summary,
        ),
    )
    # Expose the owned modal as a taskbar window so it can be located separately.
    extended_style = _WS_EX_TOPMOST | _WS_EX_APPWINDOW
    dialog = bytearray(struct.pack("<IIHhhhh", 0x80C808C0, extended_style, len(controls), 0, 0, 303, 195))
    dialog.extend(b"\0\0\0\0")  # No menu, default dialog class.
    dialog.extend((_DIALOG_TITLE + "\0").encode("utf-16-le"))
    dialog.extend(struct.pack("<H", 10))
    dialog.extend("Microsoft YaHei UI\0".encode("utf-16-le"))
    for control in controls:
        dialog.extend(b"\0" * (-len(dialog) % 4))
        dialog.extend(control)
    return bytes(dialog)


def _show_confirmation(
    summary: str, deadline: float, cancelled: Callable[[], bool] | None, *,
    application: bool = False, allow_remember: bool = False,
) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dialog_proc_type = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )
    user32.DialogBoxIndirectParamW.argtypes = (
        wintypes.HINSTANCE, ctypes.c_void_p, wintypes.HWND, dialog_proc_type, wintypes.LPARAM,
    )
    user32.DialogBoxIndirectParamW.restype = ctypes.c_ssize_t
    user32.GetForegroundWindow.argtypes = ()
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p)
    user32.SetTimer.restype = ctypes.c_size_t
    user32.SetDlgItemTextW.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.LPCWSTR)
    user32.SetDlgItemTextW.restype = wintypes.BOOL
    user32.GetDlgItem.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.GetDlgItem.restype = wintypes.HWND
    user32.EndDialog.argtypes = (wintypes.HWND, ctypes.c_ssize_t)
    user32.EndDialog.restype = wintypes.BOOL
    owner = user32.GetForegroundWindow()
    if not owner:
        return _CANCEL
    activated = False
    closing = False
    affirmative = (_APPROVE, _REMEMBER) if allow_remember else (_APPROVE,)

    def finish(hwnd, result):
        nonlocal closing
        # Closing the dialog can synchronously deactivate it. The original
        # disposition must survive that nested window message.
        closing = True
        if not user32.EndDialog(hwnd, result):
            closing = False

    @dialog_proc_type
    def on_dialog(hwnd, message, wparam, lparam):
        nonlocal activated
        if closing:
            return 0
        try:
            if cancelled is not None and cancelled():
                finish(hwnd, _CANCEL)
                return 1
            if message in (_WM_INITDIALOG, _WM_TIMER):
                remaining = math.ceil(deadline - time.monotonic())
                caption = f"请确认以下操作。{max(0, remaining)} 秒后自动拒绝。"
                if remaining <= 0 or not user32.SetDlgItemTextW(hwnd, _COUNTDOWN, caption):
                    finish(hwnd, _CANCEL)
                elif message == _WM_INITDIALOG and not user32.SetTimer(hwnd, _TIMER, 200, None):
                    finish(hwnd, _CANCEL)
                return 1
            if message == _WM_ACTIVATE:
                if wparam & 0xFFFF:
                    activated = True
                elif activated:
                    finish(hwnd, _CANCEL)
                    return 1
            elif message == _WM_CLOSE:
                finish(hwnd, _CANCEL)
                return 1
            elif message == _WM_COMMAND:
                control_id = wparam & 0xFFFF
                if control_id == _CANCEL:
                    finish(hwnd, _CANCEL)
                    return 1
                if control_id in affirmative and wparam >> 16 == 0:
                    button = user32.GetDlgItem(hwnd, control_id)
                    if not button or lparam != button:
                        return 0
                    approved = user32.GetForegroundWindow() == hwnd and time.monotonic() < deadline
                    finish(hwnd, control_id if approved else _CANCEL)
                    return 1
            return 0
        except Exception:
            finish(hwnd, _CANCEL)
            return 1

    template = ctypes.create_string_buffer(_dialog_template(summary, application=application, allow_remember=allow_remember))
    # A modal owner makes Windows restore the original application naturally on
    # dismissal. The caller retains responsibility for revalidating its target.
    return user32.DialogBoxIndirectParamW(None, template, owner, on_dialog, 0)


class _Message(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("message", wintypes.UINT), ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM), ("time", wintypes.DWORD), ("pt", wintypes.POINT),
        ("lPrivate", wintypes.DWORD),
    ]


class StopHotkey:
    """Register a global stop shortcut on an independent Windows message thread."""

    def __init__(self, callback: Callable[[], None], *, modifiers: int = 0x4003,
                 virtual_key: int = 0x7A, label: str = STOP_HOTKEY_LABEL):
        self._callback = callback
        self._modifiers = modifiers
        self._virtual_key = virtual_key
        self.label = label
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._closing = threading.Event()
        self._registered = False

    def start(self) -> bool:
        if os.name != "nt":
            return False
        if self._thread is None or not self._thread.is_alive():
            self._started.clear()
            self._closing.clear()
            self._thread = threading.Thread(target=self._run, name="gemini-stop-hotkey", daemon=True)
            self._thread.start()
        if not self._started.wait(2):
            self.close()
        return self._registered and not self._closing.is_set()

    def close(self) -> None:
        self._closing.set()
        thread = self._thread
        if thread is None or not thread.is_alive():
            return
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostThreadMessageW.argtypes = (
            wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        )
        user32.PostThreadMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW(thread.native_id, _WM_QUIT, 0, 0)
        if thread is not threading.current_thread():
            thread.join(2)

    def _run(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
            user32.RegisterHotKey.restype = wintypes.BOOL
            user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
            user32.UnregisterHotKey.restype = wintypes.BOOL
            message_args = (ctypes.POINTER(_Message), wintypes.HWND, wintypes.UINT, wintypes.UINT)
            user32.PeekMessageW.argtypes = (*message_args, wintypes.UINT)
            user32.PeekMessageW.restype = wintypes.BOOL
            user32.GetMessageW.argtypes = message_args
            user32.GetMessageW.restype = ctypes.c_int
            message = _Message()
            user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
            if self._closing.is_set() or not user32.RegisterHotKey(
                None, _HOTKEY_ID, self._modifiers, self._virtual_key,
            ):
                return
            self._registered = True
            self._started.set()
            while not self._closing.is_set() and user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == _WM_HOTKEY and message.wParam == _HOTKEY_ID and not self._closing.is_set():
                    try:
                        self._callback()
                    except Exception:
                        _LOGGER.error("Local emergency stop callback failed")
        except Exception:
            _LOGGER.warning("Local Windows stop shortcut could not be registered")
        finally:
            if self._registered:
                user32.UnregisterHotKey(None, _HOTKEY_ID)
                self._registered = False
            self._started.set()
