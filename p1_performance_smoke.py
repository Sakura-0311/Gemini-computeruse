"""Measure P1-1 on a synthetic HWND and bitmap without using the live MCP service.

Run against a tagged baseline with --ref v0.7.0-p0a, then run without --ref
using the same interpreter and sample count. Set PYTHONPATH=src in the current
worktree. Run each command again with --uia-only to measure native UIA on a
scrolling tree independently of capture and OCR. An interactive Windows
session with the OCR and capture extras is required.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from io import BytesIO
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import perf_counter


@contextmanager
def fixture_window(*, virtual_tree=False, native_text=(), render_dpi=96, owned_popup=False,
                   font_points=9, native_columns=False):
    """Yield a non-activating, synthetic window while its owner pumps messages."""
    user = ct.WinDLL("user32", use_last_error=True)
    create = user.CreateWindowExW
    create.argtypes = (wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                       ct.c_int, ct.c_int, ct.c_int, ct.c_int,
                       wt.HWND, wt.HMENU, wt.HINSTANCE, ct.c_void_p)
    create.restype = wt.HWND
    user.ShowWindow.argtypes = (wt.HWND, ct.c_int)
    user.DestroyWindow.argtypes = (wt.HWND,)
    user.SetWindowPos.argtypes = (wt.HWND, wt.HWND, *([ct.c_int] * 4), wt.UINT)
    user.PeekMessageW.argtypes = (ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
    user.TranslateMessage.argtypes = (ct.POINTER(wt.MSG),)
    user.DispatchMessageW.argtypes = (ct.POINTER(wt.MSG),)
    user.MsgWaitForMultipleObjectsEx.argtypes = (wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.DWORD)
    user.MsgWaitForMultipleObjectsEx.restype = wt.DWORD

    def make(kind, label, style, position, parent=None, control_id=None):
        ex_style = 0x08000080 if not style & 0x40000000 else 0  # NOACTIVATE | TOOLWINDOW for top-level windows
        handle = create(ex_style, kind, label, style, *position, parent, control_id, None, None)
        if not handle:
            raise ct.WinError(ct.get_last_error())
        return handle

    def pump():
        message = wt.MSG()
        while user.PeekMessageW(ct.byref(message), None, 0, 0, 1):
            user.TranslateMessage(ct.byref(message))
            user.DispatchMessageW(ct.byref(message))

    root = make("STATIC", "Gemini MCP synthetic performance fixture", 0x00CF0000, (100, 100, 640, 480))
    font = None
    popup = None
    try:
        child = 0x50000000  # WS_CHILD | WS_VISIBLE
        if virtual_tree:
            make_virtual_tree(user, make, root)
        elif native_text:
            gdi = ct.WinDLL("gdi32", use_last_error=True)
            gdi.CreateFontW.argtypes = (*([ct.c_int] * 5), *([wt.DWORD] * 8), wt.LPCWSTR)
            gdi.CreateFontW.restype = wt.HANDLE
            gdi.DeleteObject.argtypes = (wt.HANDLE,)
            user.SendMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
            font = gdi.CreateFontW(-round(font_points * render_dpi / 72), 0, 0, 0, 400,
                                   0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI")
            if not font:
                raise ct.WinError(ct.get_last_error())
            for row, label in enumerate(native_text):
                if native_columns:
                    x, y, width = 16 + (row % 2) * 190, 12 + (row // 2) * 26, 185
                else:
                    x, y, width = 16, 12 + row * 30, 430
                control = make("STATIC", label, child, (x, y, width, 25), root)
                user.SendMessageW(control, 0x0030, font, 1)  # WM_SETFONT
        else:
            for row in range(4):
                make("STATIC", f"Fixture sample line number {row}", child, (20, 36 + row * 65, 300, 30),
                     root, control_id=100 + row)
        user.ShowWindow(root, 4)  # SW_SHOWNOACTIVATE
        if owned_popup:
            popup = make("STATIC", "Gemini MCP owned test popup", 0x00CF0000, (120, 120, 320, 160), root)
            make("STATIC", "Popup-only fixture", child, (12, 12, 240, 24), popup, control_id=200)
            user.ShowWindow(popup, 4)
        pump()
        with ThreadPoolExecutor(max_workers=1) as executor:
            def call(operation, *args, **kwargs):
                request = executor.submit(operation, *args, **kwargs)
                while not request.done():
                    pump()
                    # Wake on synchronous provider messages, as an ordinary app's
                    # dispatcher does. Sleeping here delays every UIA round trip.
                    user.MsgWaitForMultipleObjectsEx(0, None, 10, 0x04FF, 0x0004)
                return request.result()
            def set_visible(visible):
                placement = wt.HWND(-1 if visible else 1)  # TOPMOST / BOTTOM
                if not user.SetWindowPos(root, placement, 0, 0, 0, 0, 0x0053):
                    raise ct.WinError(ct.get_last_error())
                pump()

            yield root, call, set_visible
    finally:
        if popup:
            user.DestroyWindow(popup)
        user.DestroyWindow(root)
        if font:
            gdi.DeleteObject(font)
        pump()


def make_virtual_tree(user, make, root):
    """Create a genuine Windows scrolling tree with deep and offscreen rows."""
    class InitControls(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("classes", wt.DWORD)]

    class TreeInsert(ct.Structure):
        _fields_ = [
            ("parent", wt.HANDLE), ("after", wt.HANDLE), ("mask", wt.UINT),
            ("item", wt.HANDLE), ("state", wt.UINT), ("state_mask", wt.UINT),
            ("text", wt.LPWSTR), ("text_limit", ct.c_int), ("image", ct.c_int),
            ("selected_image", ct.c_int), ("children", ct.c_int), ("value", wt.LPARAM),
            ("item_padding", ct.c_byte * 32),
        ]

    common = ct.WinDLL("comctl32", use_last_error=True)
    common.InitCommonControlsEx.argtypes = (ct.POINTER(InitControls),)
    assert common.InitCommonControlsEx(ct.byref(InitControls(ct.sizeof(InitControls), 2)))
    user.SendMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, ct.c_void_p)
    user.SendMessageW.restype = ct.c_ssize_t
    tree = make("SysTreeView32", "", 0x50000007, (8, 8, 570, 115), root)

    def insert(parent, label):
        node = TreeInsert(parent=parent, after=wt.HANDLE(-0xFFFE), mask=1, text=label)
        result = user.SendMessageW(tree, 0x1132, 0, ct.byref(node))  # TVM_INSERTITEMW
        assert result
        return result

    tree_root = wt.HANDLE(-0x10000)  # TVI_ROOT
    branch = tree_root
    expanded = []
    for depth in range(7):
        branch = insert(branch, f"Synthetic nested tree row {depth}")
        expanded.append(branch)
    for row in range(12):
        insert(tree_root, f"Synthetic scrolling row {row}")
    for branch in expanded[:-1]:
        user.SendMessageW(tree, 0x1102, 2, branch)  # TVM_EXPAND, TVE_EXPAND


def verify_native_uia_scope():
    from gemini_computer_use.windows import WindowsObserver, _automation

    observer = WindowsObserver()
    with fixture_window(owned_popup=True) as (hwnd, call, _):
        window = observer.window_info(hwnd)
        popup = next(item for item in observer.list_windows() if item.get("owner_hwnd") == hwnd)
        assert popup["pid"] == window["pid"] and popup["hwnd"] != hwnd

        def lookup(target, name=None, automation_id=None, control_type=None):
            with _automation() as automation:
                return observer._find_exact_ui(automation, target, name, automation_id, top_level_only=True,
                                               control_type=control_type)

        native = call(lookup, window, "Fixture sample line number 0")["elements"]
        assert len(native) == 1 and native[0]["automation_id"]
        assert call(lookup, window, automation_id=native[0]["automation_id"])["elements"] == native
        assert call(lookup, window, automation_id=native[0]["automation_id"],
                    control_type=native[0]["control_type"])["elements"] == native
        separate = call(lookup, popup, "Popup-only fixture")["elements"]
        assert len(separate) == 1 and separate[0]["automation_id"]
        assert not call(lookup, window, automation_id=separate[0]["automation_id"])["elements"]
        print("Native UIA exact Automation ID and owned-popup scope verified.")


def benchmark_uia(samples):
    from inspect import signature

    from gemini_computer_use.windows import WindowsObserver, _automation

    walk = WindowsObserver._walk_ui
    supports_filter = "include_offscreen" in signature(walk).parameters
    options = [(12, True), (2, True)]
    if supports_filter:
        options.extend(((12, False), (2, False)))

    with fixture_window(virtual_tree=True) as (handle, call, set_visible):
        set_visible(False)

        def inspect_native(max_depth, include_offscreen):
            with _automation() as automation:
                root = automation.ElementFromHandle(handle)
                flags = {"include_offscreen": include_offscreen} if supports_filter else {}
                tree = walk(automation, root, os.getpid(), 200, max_depth, **flags)
                return tree[0] if isinstance(tree, tuple) else tree

        result = {}
        for depth, offscreen in options:
            rows = []
            truncated = 0
            for _ in range(samples):
                tree, elapsed = call(milliseconds, inspect_native, depth, offscreen)
                elements = tree["elements"]
                assert any(element["name"].startswith("Synthetic ") for element in elements)
                rows.append((elapsed, len(elements), sum(item["offscreen"] for item in elements),
                             len(json.dumps(tree, separators=(",", ":")).encode("utf-8")),
                             max(item["depth"] for item in elements)))
                truncated += tree["truncated"]
            name = f"depth_{depth}_{'all' if offscreen else 'visible'}"
            result[name] = {**summarize(rows, ("ms", "nodes", "offscreen", "json_bytes", "max_depth")),
                            "truncated_samples": truncated}
        return result


def milliseconds(operation, *args, **kwargs):
    started = perf_counter()
    result = operation(*args, **kwargs)
    return result, (perf_counter() - started) * 1000


def wire_image(frame, metadata, image_format):
    from gemini_computer_use import server

    pack = getattr(server, "prepare_desktop_screenshot", None)
    if pack is None:
        encoded, encode_ms = frame, 0.0
        content = server.image_result(encoded, metadata)
    else:
        (encoded, metadata), encode_ms = milliseconds(pack, frame, metadata, image_format, 80, None)
        content = server.image_result(encoded, metadata, metadata.get("image_format", image_format))

    def serialize():
        response = [content[0], content[1].to_image_content()]
        return json.dumps([part.model_dump(by_alias=True) for part in response],
                          separators=(",", ":")).encode("utf-8")

    wire, wire_ms = milliseconds(serialize)
    return encode_ms, wire_ms, len(encoded), len(wire)


def summarize(samples, names):
    return {**{key: round(median(row[index] for row in samples), 3)
               for index, key in enumerate(names)}, "samples": len(samples)}


def benchmark(samples, *, capture_only=False):
    from importlib.util import find_spec

    from gemini_computer_use.capture_worker import wgc_available
    from gemini_computer_use.ocr_worker import OcrWorker
    from gemini_computer_use.windows import WindowsObservationError, WindowsObserver
    from ocr_smoke import fixture_frame

    observer = WindowsObserver()
    if not observer.is_interactive() or not wgc_available():
        raise RuntimeError("An interactive desktop with Windows Graphics Capture is required.")
    supported = ["png"]
    if find_spec("gemini_computer_use.image_encoding") is not None:
        supported.extend(("webp", "jpeg"))
    capture_worker = getattr(observer, "capture_worker", None)
    default_format = None if capture_worker is not None else ("webp" if "webp" in supported else "png")
    result = {}
    captures = []
    capture_errors = []
    try:
        with fixture_window() as (hwnd, call, set_visible):
            target = observer.window_info(hwnd)
            if not target:
                raise RuntimeError("Synthetic window is unavailable.")
            set_visible(True)  # The first frame needs a compositor-visible target.
            for _ in range(samples):
                try:
                    (frame, metadata), wgc_ms = call(milliseconds, observer.screenshot_background, hwnd)
                except WindowsObservationError as error:
                    capture_errors.append(error.code)
                    continue
                assert metadata["hwnd"] == hwnd and metadata["backend"] == "windows_graphics_capture"
                captures.append((frame, metadata, wgc_ms))
            result["native_wgc_ms"] = [round(elapsed, 3) for _, _, elapsed in captures]
            if capture_errors:
                result["native_wgc_errors"] = capture_errors
            if captures:
                result["native_dimensions"] = [metadata["width"], metadata["height"]]

        result["native_without_ocr"] = []
        for frame, metadata, elapsed in captures:
            encode_ms, wire_ms, _, wire_bytes = wire_image(frame, metadata, default_format)
            result["native_without_ocr"].append({
                "capture_ms": round(elapsed, 3), "encode_ms": round(encode_ms, 3),
                "base64_json_ms": round(wire_ms, 3), "wire_bytes": wire_bytes,
                "total_ms": round(elapsed + encode_ms + wire_ms, 3),
            })
        if capture_only:
            return result

        native_samples = []
        for image, meta, capture_ms in captures:
            ocr, ocr_ms = milliseconds(observer.ocr_image, image, {**meta, "input_ready": False})
            native_samples.append((image, {**meta, "ocr": ocr}, capture_ms, ocr_ms))
        image_format = "webp" if "webp" in supported else "png"
        pipeline = []
        for image, meta, capture_ms, ocr_ms in native_samples:
            encode_ms, wire_ms, _, wire_bytes = wire_image(image, meta, image_format)
            pipeline.append({
                "capture_ms": round(capture_ms, 3), "ocr_ms": round(ocr_ms, 3), "encode_ms": round(encode_ms, 3),
                "base64_json_ms": round(wire_ms, 3), "wire_bytes": wire_bytes,
                "total_ms": round(capture_ms + ocr_ms + encode_ms + wire_ms, 3),
            })
        if pipeline:
            result["native_same_frame"] = {"format": image_format, "cold": pipeline[0], "warm": pipeline[1:]}
    finally:
        if capture_worker is not None:
            capture_worker.close()
        observer.close_ocr()

    source, width, height = fixture_frame(dense=True)
    result["dense_fixture_dimensions"] = [width, height]
    worker = OcrWorker()
    try:
        ocr_samples = [milliseconds(worker.recognize, source) for _ in range(samples + 1)]
    finally:
        worker.close()
    recognition, cold = ocr_samples[0]
    assert any("OCR" in word[0] for word in recognition["words"])
    assert all(current == recognition for current, _ in ocr_samples[1:])
    result["dense_ocr_cold_ms"] = round(cold, 3)
    result["dense_ocr_warm_ms"] = [round(elapsed, 3) for _, elapsed in ocr_samples[1:]]
    result["image_response"] = {}
    image_samples = [("dense_fixture", source, {"width": width, "height": height, "ocr": recognition})]
    if captures:
        image_samples.insert(0, ("native_window", frame, metadata))
    for label, image, meta in image_samples:
        result["image_response"][label] = {
            image_format: summarize([wire_image(image, meta, image_format) for _ in range(samples)],
                                    ("encode_ms", "base64_json_ms", "image_bytes", "wire_bytes"))
            for image_format in supported
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--ref", help="Test a committed project revision without checking it out.")
    parser.add_argument("--uia-only", action="store_true", help="Measure native UIA separately from capture and OCR.")
    parser.add_argument("--capture-only", action="store_true", help="Measure native capture and encoding with OCR disabled.")
    parser.add_argument("--uia-scope", action="store_true", help="Verify native exact selectors and owned-popup boundaries.")
    args = parser.parse_args()
    if args.uia_scope:
        verify_native_uia_scope()
        return
    if not 1 <= args.samples <= 12:
        parser.error("--samples must be between 1 and 12")
    if not args.ref:
        result = benchmark_uia(args.samples) if args.uia_only else benchmark(args.samples, capture_only=args.capture_only)
        print(json.dumps(result, indent=2))
        return

    repo = Path(__file__).resolve().parent
    revision = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{args.ref}^{{commit}}"], cwd=repo, text=True,
    ).strip()
    archive = subprocess.check_output(["git", "archive", revision, "src"], cwd=repo)
    with TemporaryDirectory() as directory:
        with tarfile.open(fileobj=BytesIO(archive)) as source:
            source.extractall(directory, filter="data")
        env = {**os.environ, "PYTHONPATH": str(Path(directory) / "src")}
        mode = ["--uia-only"] if args.uia_only else (["--capture-only"] if args.capture_only else [])
        subprocess.run([sys.executable, str(Path(__file__).resolve()), "--samples", str(args.samples), *mode],
                       cwd=repo, env=env, check=True)


if __name__ == "__main__":
    main()
