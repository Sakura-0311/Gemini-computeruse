"""Verify exact expansion through the bounded worker on synthetic controls."""

from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from functools import partial
from statistics import median
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gemini_computer_use.background_uia import _arguments, _expansion_state, _perform
from gemini_computer_use.background_worker import BackgroundError, request_background
from gemini_computer_use.windows import WindowsObservationError, WindowsObserver


def fixture() -> None:
    uia = SimpleNamespace(
        ExpandCollapseState_Collapsed=0, ExpandCollapseState_Expanded=1, ExpandCollapseState_PartiallyExpanded=2,
    )
    element, automation, root = object(), object(), object()
    window = {"pid": 1}
    details = {
        "runtime_id": [12], "name": "Fixture branch", "automation_id": "branch", "control_type": "TreeItem",
        "rect": [1, 1, 30, 15], "kind": "expand_collapse",
    }
    pattern = Mock(CurrentExpandCollapseState=0)
    pattern.Expand.side_effect = lambda: setattr(pattern, "CurrentExpandCollapseState", 1)
    pattern.Collapse.side_effect = lambda: setattr(pattern, "CurrentExpandCollapseState", 0)

    def perform(initial: str, desired: str):
        descriptor = {**details, "state": initial}
        return _perform(automation, root, uia, window, (element, descriptor, pattern), descriptor, (desired,))

    def rejects(code, action, *args):
        try:
            action(*args)
        except WindowsObservationError as error:
            assert error.code == code, error.code
        else:
            raise AssertionError(f"Expected {code}")

    for invalid in (3, 999):
        pattern.CurrentExpandCollapseState = invalid
        rejects("unsupported_control", _expansion_state, uia, pattern)
    rejects("invalid_action", _arguments, "expand_collapse", {"state": "toggle"})
    pattern.CurrentExpandCollapseState = 0
    with (
        patch("gemini_computer_use.background_uia._descriptor", return_value=details) as describe,
        patch("gemini_computer_use.background_uia._window"),
        patch("gemini_computer_use.background_uia._foreground", return_value=1) as foreground,
    ):
        assert perform("collapsed", "expanded") == {"changed": True, "foreground_changed": False, "state": "expanded"}
        assert perform("expanded", "expanded") == {"changed": False, "foreground_changed": False, "state": "expanded"}
        pattern.Expand.assert_called_once()
        rejects("control_changed", perform, "collapsed", "collapsed")
        pattern.Collapse.assert_not_called()
        foreground.side_effect = [1, 2]
        assert perform("expanded", "collapsed") == {"changed": True, "foreground_changed": True, "state": "collapsed"}
        pattern.Collapse.assert_called_once()
        foreground.side_effect = None
        describe.side_effect = [details, {**details, "name": "Control changed"}]
        rejects("background_action_unknown", perform, "collapsed", "expanded")
        describe.side_effect = None
        pattern.Expand.side_effect = None
        pattern.CurrentExpandCollapseState = 0
        with patch("gemini_computer_use.background_uia._EXPANSION_WAIT_SECONDS", 0):
            rejects("background_action_unknown", perform, "collapsed", "expanded")


def native_fixture() -> None:
    observer = WindowsObserver()
    if not observer.is_interactive():
        raise RuntimeError("The native fixture requires an unlocked Windows desktop.")
    user = ctypes.WinDLL("user32", use_last_error=True)
    common = ctypes.WinDLL("comctl32", use_last_error=True)

    class InitControls(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("classes", wintypes.DWORD)]

    class TreeInsert(ctypes.Structure):
        _fields_ = [
            ("parent", wintypes.HANDLE), ("after", wintypes.HANDLE), ("mask", wintypes.UINT),
            ("item", wintypes.HANDLE), ("state", wintypes.UINT), ("state_mask", wintypes.UINT),
            ("text", wintypes.LPWSTR), ("text_limit", ctypes.c_int), ("image", ctypes.c_int),
            ("selected_image", ctypes.c_int), ("children", ctypes.c_int), ("value", wintypes.LPARAM),
            ("item_padding", ctypes.c_byte * 32),
        ]

    common.InitCommonControlsEx.argtypes = (ctypes.POINTER(InitControls),)
    assert common.InitCommonControlsEx(ctypes.byref(InitControls(ctypes.sizeof(InitControls), 2)))
    user.CreateWindowExW.argtypes = (
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    )
    user.CreateWindowExW.restype = wintypes.HWND
    user.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p)
    user.SendMessageW.restype = ctypes.c_ssize_t
    user.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user.GetPhysicalCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
    user.SetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
    user.DestroyWindow.argtypes = (wintypes.HWND,)
    user.PeekMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
    user.TranslateMessage.argtypes = user.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)

    def pump() -> None:
        message = wintypes.MSG()
        while user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            user.TranslateMessage(ctypes.byref(message))
            user.DispatchMessageW(ctypes.byref(message))

    def call(operation, *args, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(operation, *args, **kwargs)
            while not future.done():
                pump()
                time.sleep(0.01)
        return future.result()

    def request(operation: str, info: dict) -> dict:
        return call(request_background, operation, info)

    def foreground_hwnd():
        return (observer.foreground_window() or {}).get("hwnd")

    active = foreground_hwnd()
    foreground_test = "--foreground" in sys.argv[1:]
    hwnd = user.CreateWindowExW(
        0 if foreground_test else 0x08000080, "STATIC", "Gemini synthetic UIA tree fixture", 0x00CF0000,
        70, 100, 420, 280, None, None, None, None,
    )
    assert hwnd
    try:
        child = user.CreateWindowExW(
            0, "SysTreeView32", "", 0x50000007, 8, 8, 350, 200, hwnd, None, None, None,
        )
        assert child

        def insert(parent, text):
            item = TreeInsert(parent=parent, after=wintypes.HANDLE(-0xFFFE), mask=1, text=text)
            result = user.SendMessageW(child, 0x1132, 0, ctypes.byref(item))  # TVM_INSERTITEMW
            assert result
            return result

        branch = insert(wintypes.HANDLE(-0x10000), "Fixture branch")
        insert(branch, "Fixture leaf")
        user.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        pump()
        window = observer.window_info(hwnd)
        assert window and foreground_hwnd() == active
        tree = request("inspect", {"window": window, "max_nodes": 40, "max_depth": 10})
        parent = next(item for item in tree["elements"] if item["name"] == "Fixture branch")
        target = {"window": window, "runtime_id": parent["runtime_id"], "kind": "expand_collapse"}
        expected = request("describe", target)
        assert expected["state"] == "collapsed"
        result = request("perform", {**target, "expected": expected, "args": {"state": "expanded"}})
        assert result == {"changed": True, "foreground_changed": False, "state": "expanded"}
        expanded = request("describe", target)
        assert expanded["state"] == "expanded"
        result = request("perform", {**target, "expected": expanded, "args": {"state": "expanded"}})
        assert result == {"changed": False, "foreground_changed": False, "state": "expanded"}
        tree = request("inspect", {"window": window, "max_nodes": 40, "max_depth": 10})
        leaf = next(item for item in tree["elements"] if item["name"] == "Fixture leaf")
        try:
            request("describe", {**target, "runtime_id": leaf["runtime_id"]})
        except BackgroundError as error:
            assert error.code == "unsupported_control"
        else:
            raise AssertionError("The tree leaf was accepted as expandable")
        result = request("perform", {**target, "expected": expanded, "args": {"state": "collapsed"}})
        assert result == {"changed": True, "foreground_changed": False, "state": "collapsed"}
        assert foreground_hwnd() == active, "The foreground HWND changed independently of the verified actions"
        if foreground_test:
            checkbox = user.CreateWindowExW(
                0, "Button", "Gemini native toggle fixture", 0x50000003, 8, 210, 280, 24, hwnd,
                wintypes.HMENU(90), None, None,
            )
            assert checkbox
            user.ShowWindow(hwnd, 5)  # SW_SHOW
            user.SetForegroundWindow(hwnd)
            pump()
            assert foreground_hwnd() == hwnd, "Windows did not activate the disposable fixture."
            window = observer.window_info(hwnd)
            tree = request("inspect", {"window": window, "max_nodes": 40, "max_depth": 10})
            control = next(item for item in tree["elements"] if item["name"] == "Gemini native toggle fixture")
            target = {"window": window, "runtime_id": control["runtime_id"]}
            expected = request("foreground_describe", target)
            assert expected["native"]
            before, after = wintypes.POINT(), wintypes.POINT()
            assert user.SendMessageW(checkbox, 0xF0, 0, None) == 0  # BM_GETCHECK
            assert user.GetPhysicalCursorPos(ctypes.byref(before))
            result = request("foreground_click", {**target, "expected": expected})
            assert result == {"delivered": True, "method": "Toggle"}
            assert user.GetPhysicalCursorPos(ctypes.byref(after))
            assert user.SendMessageW(checkbox, 0xF0, 0, None) == 1
            assert (before.x, before.y) == (after.x, after.y)
            print(f"Foreground native Toggle passed at physical DPI {window['dpi']}.")
            if "--foreground-ocr" in sys.argv[1:]:
                assert user.SetWindowTextW(checkbox, "MCP-OCR-140")
                pump()
                _, meta = call(observer.screenshot, hwnd)
                left, top, _, _ = meta["rect"]
                sx, sy = meta["pixel_to_screen_scale"]
                x1, y1, x2, y2 = control["rect"]
                region = [max(0, round((x1 - left) / sx)), max(0, round((y1 - top) / sy)),
                          min(meta["width"], round((x2 - left) / sx)), min(meta["height"], round((y2 - top) / sy))]

                def measure():
                    read = partial(observer.ocr_window, hwnd, region=region)
                    samples = []
                    for _ in range(5):
                        started = time.perf_counter()
                        last = read()
                        samples.append((time.perf_counter() - started) * 1000)
                    return last, samples

                recognized, elapsed = call(measure)
                text = "".join(word["text"] for word in recognized["words"])
                assert "MCP-OCR-140" in text, text
                assert recognized["coordinate_space"] == "screen_physical_pixels"
                assert all(x1 <= word["rect"][0] <= word["rect"][2] <= x2
                           and y1 <= word["rect"][1] <= word["rect"][3] <= y2 for word in recognized["words"])
                print(f"Foreground native OCR used {recognized['engine']}: {len(elapsed)} fresh captures, "
                      f"warm median {median(elapsed[1:]):.2f} ms, warm max {max(elapsed[1:]):.2f} ms.")
    finally:
        observer.capture_worker.close()
        observer.close_ocr()
        user.DestroyWindow(hwnd)
        pump()


if __name__ == "__main__":
    fixture()
    if "--native" in sys.argv[1:] or "--foreground" in sys.argv[1:]:
        native_fixture()
    print("Background expansion fixture passed.")
