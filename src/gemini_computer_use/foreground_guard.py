"""Observe local takeover during an authorized foreground input delivery."""

from contextvars import ContextVar
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from threading import Event, Thread
from typing import Callable


@dataclass(frozen=True)
class InputTarget:
    rect: tuple[int, int, int, int]
    validate: Callable[[], None]
    chunk: str | None = None
    commit: Callable[[Callable[[], int]], int] | None = None


input_target: ContextVar[InputTarget | None] = ContextVar("input_target", default=None)


class Takeover:
    def __init__(self, x: int, y: int):
        self.origin = (x, y)
        self.interrupted = Event()

    def mouse(self, x: int, y: int, *, injected: bool) -> None:
        dx, dy = x - self.origin[0], y - self.origin[1]
        if injected:
            self.origin = (x, y)
        elif dx * dx + dy * dy > 25 * 25:
            self.interrupted.set()

    def escape(self, *, injected: bool) -> None:
        if not injected:
            self.interrupted.set()


class _MouseHook(ct.Structure):
    _fields_ = [
        ("point", wt.POINT), ("data", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


class _KeyHook(ct.Structure):
    _fields_ = [
        ("key", wt.DWORD), ("scan", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


_HOOK = ct.WINFUNCTYPE(ct.c_ssize_t, ct.c_int, wt.WPARAM, wt.LPARAM)
_user = ct.WinDLL("user32", use_last_error=True)
_kernel = ct.WinDLL("kernel32", use_last_error=True)


def _api(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = args
    return function


_install = _api(_user, "SetWindowsHookExW", wt.HANDLE, ct.c_int, _HOOK, wt.HINSTANCE, wt.DWORD)
_unhook = _api(_user, "UnhookWindowsHookEx", wt.BOOL, wt.HANDLE)
_next = _api(_user, "CallNextHookEx", ct.c_ssize_t, wt.HANDLE, ct.c_int, wt.WPARAM, wt.LPARAM)
_peek = _api(_user, "PeekMessageW", wt.BOOL, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
_get = _api(_user, "GetMessageW", ct.c_int, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_dispatch = _api(_user, "DispatchMessageW", ct.c_ssize_t, ct.POINTER(wt.MSG))
_post = _api(_user, "PostThreadMessageW", wt.BOOL, wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
_quit = _api(_user, "PostQuitMessage", None, ct.c_int)
_create = _api(_user, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
               ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
_layer = _api(_user, "SetLayeredWindowAttributes", wt.BOOL, wt.HWND, wt.DWORD, wt.BYTE, wt.DWORD)
_position = _api(_user, "SetWindowPos", wt.BOOL, wt.HWND, wt.HWND, ct.c_int, ct.c_int,
                 ct.c_int, ct.c_int, wt.UINT)
_destroy = _api(_user, "DestroyWindow", wt.BOOL, wt.HWND)
_cursor = _api(_user, "GetPhysicalCursorPos", wt.BOOL, ct.POINTER(wt.POINT))
_dpi = _api(_user, "SetThreadDpiAwarenessContext", wt.HANDLE, wt.HANDLE)
_thread_id = _api(_kernel, "GetCurrentThreadId", wt.DWORD)
_module = _api(_kernel, "GetModuleHandleW", wt.HINSTANCE, wt.LPCWSTR)


def pointer_at(x: int, y: int) -> bool:
    point = wt.POINT()
    return bool(_cursor(ct.byref(point))) and (point.x, point.y) == (x, y)


def _border(rect: tuple[int, int, int, int]):
    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    size = min(3, width, height)
    if size <= 0:
        return
    yield left, top, width, size
    yield left, bottom - size, width, size
    yield left, top, size, height
    yield right - size, top, size, height


class ForegroundGuard:
    def __init__(self, rect: tuple[int, int, int, int], *, overlay: bool = True):
        point = wt.POINT()
        if not _cursor(ct.byref(point)):
            raise OSError("Could not read the local pointer.")
        self.takeover = Takeover(point.x, point.y)
        self.interrupted = self.takeover.interrupted
        self._rect = rect
        self._overlay = overlay
        self._ready = Event()
        self._closing = Event()
        self._finished = Event()
        self._ok = False
        self._thread_id = 0
        self._thread = Thread(target=self._run, name="foreground-input-guard", daemon=True)

    def __enter__(self):
        self._thread.start()
        if not self._ready.wait(0.5) or not self._ok:
            self.close()
            raise OSError("Could not start the local foreground guard.")
        return self

    def __exit__(self, *_):
        self.close()

    @property
    def healthy(self):
        return self._ok and not self._finished.is_set()

    def close(self) -> None:
        self._closing.set()
        if self._thread_id:
            _post(self._thread_id, 0x0012, 0, 0)  # WM_QUIT
        self._thread.join(0.5)

    def _run(self) -> None:
        msg = wt.MSG()
        _peek(ct.byref(msg), None, 0, 0, 0)
        self._thread_id = _thread_id()
        previous_dpi = _dpi(wt.HANDLE(-4))  # PER_MONITOR_AWARE_V2
        hooks, windows = [], []

        @_HOOK
        def mouse(code, message, data):
            if code == 0 and message == 0x0200:  # WM_MOUSEMOVE
                event = ct.cast(data, ct.POINTER(_MouseHook)).contents
                self.takeover.mouse(event.point.x, event.point.y, injected=bool(event.flags & 3))
                if self.interrupted.is_set():
                    _quit(0)
            return _next(None, code, message, data)

        @_HOOK
        def keyboard(code, message, data):
            if code == 0 and message in {0x0100, 0x0104}:  # Key down and system key down
                event = ct.cast(data, ct.POINTER(_KeyHook)).contents
                if event.key == 0x1B:  # Escape
                    self.takeover.escape(injected=bool(event.flags & 0x12))
                    if self.interrupted.is_set():
                        _quit(0)
            return _next(None, code, message, data)

        try:
            if not previous_dpi or self._closing.is_set():
                return
            module = _module(None)
            for kind, callback in ((14, mouse), (13, keyboard)):  # Low-level mouse, then keyboard
                hook = _install(kind, callback, module, 0)
                if not hook:
                    return
                hooks.append(hook)
            for geometry in _border(self._rect) if self._overlay else ():
                # TOOLWINDOW | NOACTIVATE | LAYERED | TRANSPARENT; popup, black static rectangle.
                hwnd = _create(0x080800A0, "STATIC", "", 0x80000004, *geometry, None, None, module, None)
                if not hwnd:
                    return
                windows.append(hwnd)
                if not _layer(hwnd, 0, 215, 2) or not _position(hwnd, wt.HWND(-1), *geometry, 0x0050):
                    return
            self._ok = not self._overlay or len(windows) == 4
            self._ready.set()
            while self._ok and not self._closing.is_set() and _get(ct.byref(msg), None, 0, 0) > 0:
                _dispatch(ct.byref(msg))
        finally:
            for hook in reversed(hooks):
                _unhook(hook)
            for hwnd in reversed(windows):
                _destroy(hwnd)
            if previous_dpi:
                _dpi(previous_dpi)
            self._finished.set()
            self._ready.set()
