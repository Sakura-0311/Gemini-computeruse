"""Read the active Explorer folder through a bounded, read-only Shell worker."""

import ctypes as ct
from ctypes import wintypes as wt
import json
import subprocess
import sys

from .desktop_auth import window_identity
from .windows import _read_window, _user, _winapi, _window_class, WindowsObserver
from .worker_job import start_python_worker


_CALLBACK = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
_enum_children = _winapi(_user, "EnumChildWindows", wt.BOOL, wt.HWND, _CALLBACK, wt.LPARAM)
_MAX_SELECTED = 20
EXPLORER_WINDOW_CLASSES = frozenset({"CabinetWClass", "ExploreWClass"})


def read_explorer(window: dict) -> dict:
    if (window.get("process", "").casefold() != "explorer.exe"
            or window.get("class_name") not in EXPLORER_WINDOW_CLASSES):
        return {"status": "unsupported_window"}
    try:
        with start_python_worker(__name__) as process:
            try:
                data, _ = process.communicate(json.dumps(window_identity(window)).encode("utf-8"), timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                return {"status": "timeout"}
            if process.returncode or len(data) > 80_000:
                return {"status": "unavailable"}
            return json.loads(data)
    except (OSError, ValueError):
        return {"status": "unavailable"}


def _tab_count(hwnd: int) -> int:
    tabs = 0

    @_CALLBACK
    def collect(child, _parameter):
        nonlocal tabs
        label = ct.create_unicode_buffer(80)
        _window_class(child, label, len(label))
        if label.value == "ShellTabWindowClass":
            tabs += 1
        return tabs < 2

    _enum_children(hwnd, collect, 0)
    return tabs


def _same_foreground(observer, identity):
    current = observer.foreground_window()
    return bool(current and window_identity(current) == identity)


def _known_tab(hwnd: int) -> bool:
    count = _tab_count(hwnd)
    return count == 1 if sys.getwindowsversion().build >= 22000 else count <= 1


def _read_shell_window(identity: tuple) -> dict:
    from comtypes.client import CreateObject

    hwnd = identity[0]
    observer = WindowsObserver()
    window = _read_window(hwnd)
    if (not window or window_identity(window) != identity or not _same_foreground(observer, identity)
            or str(window.get("process", "")).casefold() != "explorer.exe"):
        return {"status": "window_changed"}
    # The automation collection cannot reliably distinguish multiple tabs sharing a HWND.
    if not _known_tab(hwnd):
        return {"status": "ambiguous_tab"}
    windows = CreateObject("Shell.Application", dynamic=True).Windows()
    count = int(windows.Count)
    if count > 64:
        return {"status": "unavailable"}
    matches = []
    for index in range(count):
        item = windows.Item(index)
        if item is not None and int(item.HWND) == hwnd:
            matches.append(item)
    if len(matches) != 1:
        return {"status": "ambiguous_tab"}
    document = matches[0].Document
    location = str(document.Folder.Self.Path)
    collection = document.SelectedItems()
    count = int(collection.Count)
    selected = [str(collection.Item(index).Path) for index in range(min(count, _MAX_SELECTED))]
    bounded = [path for path in selected if len(path) <= 2048]
    if (not _same_foreground(observer, identity) or not _known_tab(hwnd)
            or str(matches[0].Document.Folder.Self.Path) != location):
        return {"status": "window_changed"}
    if len(location) > 2048:
        return {"status": "unavailable"}
    return {"status": "ok", "path": location, "selected": bounded,
            "truncated": count > _MAX_SELECTED or len(bounded) != len(selected)}


if __name__ == "__main__":
    try:
        expected = tuple(json.loads(sys.stdin.buffer.read(4096)))
        result = _read_shell_window(expected)
    except Exception:
        result = {"status": "unavailable"}
    print(json.dumps(result, ensure_ascii=True))
