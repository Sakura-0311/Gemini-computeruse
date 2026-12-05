"""Exercise the observation API and optionally capture only synthetic native windows."""

from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from contextlib import nullcontext
from io import BytesIO
import json
from math import hypot
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from desktop_smoke import FixtureObserver, fixture_approvals
from gemini_computer_use.capture_worker import _capture, _client_crop, _wgc_frame, request_capture, wgc_available
from gemini_computer_use.desktop import Desktop
from gemini_computer_use.input_devices import ActionRejected
from gemini_computer_use.windows import WindowsObservationError, WindowsObserver, _client_bounds, _eligible_window


def fixture_observation() -> None:
    observer = FixtureObserver()
    with TemporaryDirectory() as folder, fixture_approvals():
        desktop = Desktop(observer, Event(), Event(), Path(folder) / "policy.json")
        with patch.object(desktop, "approve"):
            selected = desktop.select(background=True)
        lease = selected["lease"]
        png, combined = desktop.observe_window(lease)
        assert png == observer.png and combined["input_ready"] and combined["accessibility"]["document_text"] == "synthetic"
        with patch.object(observer, "inspect_state", side_effect=WindowsObservationError("uia_timeout", "Fixture timeout")):
            png, visual = desktop.observe_window(lease, include_text=False)
            assert png == observer.png and "accessibility" not in visual
            png, fallback = desktop.observe_window(lease)
            assert png == observer.png and fallback["accessibility_error"]["code"] == "uia_timeout"
        png, text_only = desktop.observe_window(lease, include_screenshot=False)
        assert png is None and text_only["accessibility"]["document_text"] == "synthetic"

        observer.other.update(owner_hwnd=observer.editor["hwnd"])
        first, second = desktop.list_windows(selected["desktop_session"])["windows"]
        assert second["owner_window"] == first["window"]
        observer.active = observer.other
        try:
            desktop.screenshot(lease)
        except WindowsObservationError as error:
            assert error.code == "foreground_changed"
        else:
            raise AssertionError("A foreground request observed the background window")
        with patch.object(observer, "screenshot_background", return_value=(
            observer.png, {"backend": "windows_graphics_capture"},
        ), create=True):
            png, background = desktop.screenshot(lease, allow_background=True)
            assert png == observer.png and not background["input_ready"] and background["observation"] is None
        with patch.object(observer, "focus_window", return_value=False), patch.object(desktop, "approve"):
            refused = desktop.select_window(first["window"], selected["desktop_session"], True)
        assert not refused["foreground"] and refused["activation"] == "foreground_activation_failed"


def fixture_observed_click() -> None:
    observer = FixtureObserver()
    left = {
        "name": "Delete record", "automation_id": "action", "runtime_id": [51], "control_type": "Button",
        "enabled": True, "password": False, "offscreen": False, "pid": 5, "rect": [2, 2, 22, 22],
    }
    right = {**left, "runtime_id": [52], "rect": [38, 38, 60, 60]}

    def expect_rejection(desktop, lease, token, *, runtime_id=None):
        try:
            desktop.click_element(lease, None, None, runtime_id or [52], token)
        except (ActionRejected, WindowsObservationError):
            return
        raise AssertionError("Invalid observation or moved control was accepted")

    with TemporaryDirectory() as folder, fixture_approvals():
        desktop = Desktop(observer, Event(), Event(), Path(folder) / "policy.json")

        def describe(operation, request, check):
            assert operation == "foreground_describe"
            check()
            return {**right, "native": False}

        with (
            patch.object(desktop, "approve") as approve,
            patch("gemini_computer_use.desktop.request_background", side_effect=describe),
            patch.object(observer, "inspect_state", return_value={"elements": [left, right]}),
            patch.object(observer, "elements_at_point", wraps=observer.elements_at_point) as hit,
            patch("gemini_computer_use.desktop.user32.SetPhysicalCursorPos", return_value=True) as move,
            patch("gemini_computer_use.desktop.send_input") as send,
        ):
            lease = desktop.select()["lease"]
            approve.reset_mock()
            _, visual = desktop.observe_window(lease, include_text=False)
            expect_rejection(desktop, lease, visual["observation"])
            _, combined = desktop.observe_window(lease)
            token = combined["observation"]
            expect_rejection(desktop, lease, visual["observation"])
            expect_rejection(desktop, lease, token, runtime_id=[999])
            observer.point_path = [left]
            expect_rejection(desktop, lease, token)
            assert not send.called and not approve.called

            observer.point_path = [right]
            approve.side_effect = lambda *args, **kwargs: setattr(observer, "point_path", [left])
            expect_rejection(desktop, lease, token)
            assert not send.called and approve.call_args.kwargs["risk"] == "L3"
            approve.side_effect = None
            observer.point_path = [right]
            _, combined = desktop.observe_window(lease)
            token = combined["observation"]
            ref = combined["accessibility"]["elements"][1]["element_ref"]
            assert ref.startswith("e_")
            observer.editor["dpi"] = 120
            try:
                desktop.click_element(lease, None, None, observation=token, element_ref=ref)
            except ActionRejected as error:
                assert error.code == "stale_observation"
            else:
                raise AssertionError("A reference survived a DPI change.")
            observer.editor["dpi"] = 96
            assert desktop.click_element(lease, None, None, observation=token, element_ref=ref)["delivered"]
            assert hit.call_args.args[-2:] == (49, 49) and move.call_args.args == (49, 49)
            assert send.call_count == 1 and approve.call_args.kwargs["risk"] == "L3"
            expect_rejection(desktop, lease, token)
            assert send.call_count == 1

            for coord in ((0, 0), (1000, 1000)):
                _, fresh = desktop.screenshot(lease)
                assert desktop.click(lease, fresh["observation"], *coord, coord_space="normalized_1000")["delivered"]
                assert move.call_args.args == ((0, 0) if coord[0] == 0 else (63, 63))
                expect_rejection(desktop, lease, fresh["observation"])
            _, fresh = desktop.screenshot(lease)
            assert desktop.scroll(lease, 1, x=500, y=500, observation=fresh["observation"],
                                  coord_space="normalized_1000")["delivered"]
            assert move.call_args.args == (32, 32)
            _, fresh = desktop.screenshot(lease)
            assert desktop.drag(lease, fresh["observation"], [(0, 0), (1000, 1000)],
                                coord_space="normalized_1000")["delivered"]


def fixture_foreground_crop() -> None:
    # Geometry measured on the native Notepad reproduction, including the one-pixel frame insets.
    frame, client = [47, 40, 1473, 762], [48, 40, 1472, 761]
    assert _client_crop(frame, client, (1426, 722)) == (1, 0, 1425, 721)
    assert _client_crop(frame, client, (1425, 722)) is None
    assert _client_crop(frame, [46, 40, 1472, 761], (1426, 722)) is None

    callbacks = {}
    control = Mock()
    with Image.new("RGBA", (8, 5), "#bb0000") as raw:
        raw.paste("#1133cc", (1, 1, 7, 4))
        pixels = raw.tobytes("raw", "BGRA")
    frame_data = SimpleNamespace(width=8, height=5, frame_buffer=SimpleNamespace(tobytes=lambda: pixels))
    capture = SimpleNamespace(
        event=lambda handler: callbacks.__setitem__(handler.__name__, handler),
        start=lambda: callbacks["on_frame_arrived"](frame_data, control),
    )
    module = SimpleNamespace(WindowsCapture=Mock(return_value=capture))
    with patch.dict(sys.modules, {"windows_capture": module}):
        png, size, original = _wgc_frame(101, ([47, 40, 55, 45], [48, 41, 54, 44]))
    with Image.open(BytesIO(png)) as captured:
        assert size == original == captured.size == (6, 3)
        assert captured.getcolors() == [(18, (17, 51, 204))]
    control.stop.assert_called_once()

    window = FixtureObserver().editor
    request = json.dumps({"window": window, "wgc": True, "client_only": True}).encode()
    observer = Mock()
    observer._target.return_value = window
    observer._screenshot_native.return_value = (b"foreground fallback", {"backend": "pillow"})
    with (
        patch("gemini_computer_use.windows.WindowsObserver", return_value=observer),
        patch("gemini_computer_use.windows._extended_frame_bounds", return_value=frame),
        patch("gemini_computer_use.windows._client_bounds", return_value=client),
        patch("gemini_computer_use.capture_worker._wgc_frame", side_effect=WindowsObservationError("capture_geometry", "fixture")) as wgc,
    ):
        _, metadata = _capture(request)
        assert metadata == {"backend": "pillow", "capture_fallback": "capture_geometry"}
        assert observer._verify_wgc_protection.call_count == 2
        observer._screenshot_native.reset_mock()
        observer._verify_wgc_protection.side_effect = WindowsObservationError("sensitive_window", "fixture")
        wgc.reset_mock()
        try:
            _capture(request)
        except WindowsObservationError as error:
            assert error.code == "sensitive_window"
        else:
            raise AssertionError("A protected window was permitted")
        assert not observer._screenshot_native.called and not wgc.called


def fixture_physical_geometry() -> None:
    expected = [-97, -75, 83, 45]

    def read_client(hwnd, pointer):
        assert hwnd == 101
        rect = pointer._obj
        rect.left, rect.top, rect.right, rect.bottom = 0, 0, 120, 80
        return True

    def translate_client(hwnd, desktop, points, count):
        assert hwnd == 101 and desktop is None and count == 2
        assert (points[0].x, points[0].y, points[1].x, points[1].y) == (0, 0, 120, 80)
        points[0].x, points[0].y, points[1].x, points[1].y = expected
        return 1

    def conversion_failed(*_):
        ctypes.set_last_error(1400)  # ERROR_INVALID_WINDOW_HANDLE
        return 0

    with (
        patch("gemini_computer_use.windows._physical_coordinates", side_effect=nullcontext),
        patch("gemini_computer_use.windows._client_rect", side_effect=read_client),
        patch("gemini_computer_use.windows._map_window_points", side_effect=translate_client) as convert,
    ):
        assert _client_bounds(101) == expected  # Physical fixture with a negative origin.
        convert.side_effect = None
        convert.return_value = 0
        assert _client_bounds(101) == [0, 0, 120, 80]  # A zero offset can be valid.
        convert.side_effect = conversion_failed
        try:
            _client_bounds(101)
        except WindowsObservationError as error:
            assert error.code == "window_unavailable"
        else:
            raise AssertionError("Client conversion failure returned coordinates")

    frame = [-100, -80, 86, 50]
    assert _client_crop(frame, expected, (186, 130)) == (3, 5, 183, 125)
    window = {**FixtureObserver().editor, "dpi": 144}
    meta = WindowsObserver._wgc_metadata(window, (90, 60), (180, 120), frame_rect=frame, client_rect=expected)
    assert meta["hwnd"] == window["hwnd"] and meta["dpi"] == 144
    assert meta["rect"] == expected and meta["pixel_to_screen_scale"] == [2, 2]


def fixture_capture_binding() -> None:
    editor = FixtureObserver().editor
    hwnd = editor["hwnd"] + 1
    frame = [-101, 9, 79, 129]
    dialog = {**editor, "hwnd": hwnd, "owner_hwnd": editor["hwnd"], "dpi": 144,
              "class_name": "#32770", "title": "", "rect": frame}
    menu = {**dialog, "class_name": "#32768"}
    with (
        patch("gemini_computer_use.windows._ancestor", return_value=hwnd),
        patch("gemini_computer_use.windows._dwm_attribute", return_value=0),
        patch("gemini_computer_use.windows._read_window", side_effect=[dialog, menu]),
    ):
        assert _eligible_window(hwnd) == dialog
        assert _eligible_window(hwnd) is None  # A native menu is not implicitly part of the owner's lease.

    def reject_capture(payload, code):
        try:
            _capture(payload)
        except WindowsObservationError as error:
            assert error.code == code, error.code
        else:
            raise AssertionError("A stale window capture was accepted")

    observer = WindowsObserver()
    payload = json.dumps({"window": dialog, "wgc": True}).encode()
    png = FixtureObserver().png
    with (
        patch.object(observer, "_capture_target", return_value=dialog) as target,
        patch.object(observer, "_verify_wgc_protection"),
        patch("gemini_computer_use.windows.WindowsObserver", return_value=observer),
        patch("gemini_computer_use.windows._extended_frame_bounds", return_value=frame) as bounds,
        patch("gemini_computer_use.capture_worker._wgc_frame", return_value=(png, (90, 60), (180, 120))) as wgc,
    ):
        _, metadata = _capture(payload)
        wgc.assert_called_once_with(hwnd, None)
        assert metadata["rect"] == frame and metadata["hwnd"] == hwnd
        assert metadata["scope"] == "window_frame" and metadata["pixel_to_screen_scale"] == [2, 2]
        wgc.reset_mock()
        for updated in ({**dialog, "owner_hwnd": 700}, {**dialog, "dpi": 192},
                        {**dialog, "rect": [10, 9, 190, 129]}, editor):
            target.return_value = updated
            reject_capture(payload, "window_changed")
        wgc.assert_not_called()
        target.return_value = dialog
        bounds.side_effect = [frame, [-100, 9, 80, 129]]
        reject_capture(payload, "window_changed")
        wgc.assert_called_once_with(hwnd, None)

    stable = {"hwnd": hwnd, "dpi": 144, "backend": "windows_graphics_capture", "scope": "window_frame"}
    result = Mock(returncode=0)
    with patch("gemini_computer_use.capture_worker.subprocess.run", return_value=result):
        for metadata in ({**stable, "hwnd": editor["hwnd"]}, {**stable, "dpi": 96},
                         {**stable, "scope": "window_client"}, {**stable, "backend": "pillow"}):
            result.stdout = json.dumps({"metadata": metadata}).encode() + b"\n" + png
            try:
                request_capture(dialog, wgc=True)
            except WindowsObservationError as error:
                assert error.code == "capture_failed"
            else:
                raise AssertionError("A worker response belonging to another capture was accepted")
        result.stdout = json.dumps({"metadata": stable}).encode() + b"\n" + png
        assert request_capture(dialog, wgc=True) == (png, stable)


def native_occlusion() -> None:
    if not wgc_available():
        raise RuntimeError("Install the Windows capture extra before running the native fixture.")
    observer = WindowsObserver()
    if not observer.is_interactive():
        raise RuntimeError("The native fixture requires an unlocked interactive Windows desktop.")
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.CreateWindowExW.argtypes = (
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    )
    user.CreateWindowExW.restype = wintypes.HWND
    user.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, *([ctypes.c_int] * 4), wintypes.UINT)
    user.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user.DestroyWindow.argtypes = (wintypes.HWND,)
    user.PeekMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
    user.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
    user.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)

    def make_window(title: str, *, cover: bool = False, owner=None):
        hwnd = user.CreateWindowExW(
            0x08000080, "STATIC", title, 0x00CF0000,
            100, 100, 330 if cover else 280, 210 if cover else 160, owner, None, None, None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        user.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        if not user.SetWindowPos(hwnd, wintypes.HWND(-1), 100, 100, 0, 0, 0x0051):  # TOPMOST, SHOW, NOACTIVATE, NOSIZE
            raise ctypes.WinError(ctypes.get_last_error())
        return hwnd

    def pump() -> None:
        message = wintypes.MSG()
        while user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            user.TranslateMessage(ctypes.byref(message))
            user.DispatchMessageW(ctypes.byref(message))

    def capture(hwnd: int):
        target = observer.window_info(hwnd)
        assert target, "Fixture was not independently eligible for capture"
        with ThreadPoolExecutor(max_workers=1) as executor:
            request = executor.submit(observer.screenshot_background, hwnd)
            while not request.done():
                pump()
                time.sleep(0.01)
        png, metadata = request.result()
        assert metadata["backend"] == "windows_graphics_capture" and metadata["hwnd"] == hwnd
        with Image.open(BytesIO(png)) as image:
            return image.size, image.tobytes()

    target = make_window("Gemini test target")
    cover = None
    try:
        pump()
        outer = observer.window_info(target)["rect"]
        client = _client_bounds(target)
        width, height = client[2] - client[0], client[3] - client[1]
        errors = []
        for x, y in ((0, 0), (250, 750), (500, 500), (1000, 1000)):
            px, py = Desktop._normalized_point(client, x, y)
            errors.append(hypot(px - client[0] - (width - 1) * x / 1000,
                                py - client[1] - (height - 1) * y / 1000))
        assert max(errors) < 3
        print(f"Native Windows window DPI {observer.window_info(target)['dpi']}: "
              f"max normalized conversion error {max(errors):.3f} physical px.")
        assert outer[0] <= client[0] < client[2] <= outer[2]
        assert outer[1] <= client[1] < client[3] <= outer[3]
        reference = capture(target)
        cover = make_window("Gemini test covering window", cover=True)
        pump()
        windows = observer.list_windows()
        handles = [item["hwnd"] for item in windows]
        assert handles.index(cover) < handles.index(target), "The cover was behind the target"
        under, over = (next(item["rect"] for item in windows if item["hwnd"] == hwnd) for hwnd in (target, cover))
        assert over[0] <= under[0] and over[1] <= under[1] and over[2] >= under[2] and over[3] >= under[3]
        assert capture(target) == reference, "The capture did not preserve the occluded window pixels"

        dialog = make_window("Gemini test owned dialog", owner=target)
        try:
            pump()
            assert observer.window_info(dialog)["owner_hwnd"] == target
            capture(dialog)
            assert capture(target) == reference, "The owner capture included its separately targeted dialog."
        finally:
            user.DestroyWindow(dialog)

        password = user.CreateWindowExW(
            0, "EDIT", "", 0x50000020, 20, 20, 120, 28, target, None, None, None,
        )  # WS_CHILD | WS_VISIBLE | ES_PASSWORD
        assert password, "The protected fixture control could not be created"
        pump()
        try:
            capture(target)
        except WindowsObservationError as error:
            assert error.code == "sensitive_window", error.code
        else:
            raise AssertionError("The capture included a protected control")
        user.DestroyWindow(password)
        pump()
        assert capture(target) == reference, "The capture worker did not recover after a protected window was denied."
    finally:
        observer.capture_worker.close()
        if cover:
            user.DestroyWindow(cover)
        user.DestroyWindow(target)
        pump()


def fixture_ocr_region() -> None:
    source = BytesIO()
    with Image.new("RGB", (64, 64), "white") as frame:
        frame.putpixel((9, 18), (11, 22, 33))
        frame.save(source, "PNG")
    region = [8, 16, 24, 40]
    meta = {"width": 64, "height": 64, "rect": [-16, 8, 80, 104], "pixel_to_screen_scale": [1.5, 1.5]}
    png = WindowsObserver._crop_ocr_image(source.getvalue(), meta, region)
    with Image.open(BytesIO(png)) as frame:
        assert frame.size == (16, 24) and frame.getpixel((1, 2)) == (11, 22, 33)
    for invalid in ([0, 1, 65, 2], [2, 3, 2, 5]):
        try:
            WindowsObserver._crop_ocr_image(source.getvalue(), meta, invalid)
        except WindowsObservationError as error:
            assert error.code == "invalid_ocr_region"
        else:
            raise AssertionError("An out-of-image or empty OCR region passed validation.")
    word = WindowsObserver._ocr_word("test", 1, [-2, 2, 25, 40], {**meta, "region": region})
    assert word["rect"] == [-4, 35, 20, 68]
    image = {"rect": [0, 0, 64, 64], "pixel_to_screen_scale": [1, 1], "region": region}
    word = WindowsObserver._ocr_word("test", 1, [1, 2, 3, 4], image)
    assert word["rect"] == [9, 18, 11, 20]


if __name__ == "__main__":
    fixture_observation()
    fixture_observed_click()
    fixture_foreground_crop()
    fixture_physical_geometry()
    fixture_capture_binding()
    fixture_ocr_region()
    if "--native" in sys.argv[1:]:
        native_occlusion()
    print("Window observation fixture passed.")
