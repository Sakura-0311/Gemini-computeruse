"""Test weak UIA classification, frame comparison, and their observation-to-click integration."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import Mock

from PIL import Image

from gemini_computer_use.desktop import Desktop, _ROI_REPAINT_WAIT_SECONDS
from gemini_computer_use.roi_diff import expand_roi, no_visual_change, point_roi, roi_changed
from gemini_computer_use.screen_marks import count_effective_controls
from gemini_computer_use.windows import WindowsObservationError, WindowsObserver, weak_uia_window


def _png(size=(100, 100), fill=(10, 10, 10)) -> bytes:
    with Image.new("RGB", size, fill) as image:
        with BytesIO() as buffer:
            image.save(buffer, "PNG")
            return buffer.getvalue()


def _png_with_patch(size, fill, patch_box, patch_fill) -> bytes:
    with Image.new("RGB", size, fill) as image:
        image.paste(Image.new("RGB", (patch_box[2] - patch_box[0], patch_box[3] - patch_box[1]), patch_fill),
                    patch_box[:2])
        with BytesIO() as buffer:
            image.save(buffer, "PNG")
            return buffer.getvalue()


class CountEffectiveControlsTests(unittest.TestCase):
    def test_counts_only_usable_marked_controls(self):
        elements = [
            {"control_type": "Button", "runtime_id": [1], "enabled": True},
            {"control_type": "Edit", "runtime_id": [2], "enabled": True, "editable": True},
            {"control_type": "Pane", "runtime_id": [3], "enabled": True},  # Not in _CONTROLS, not editable.
            {"control_type": "Button", "runtime_id": [4], "enabled": True, "offscreen": True},  # Offscreen.
            {"control_type": "Button", "runtime_id": [5], "enabled": True, "password": True},  # Password.
            {"control_type": "Button", "runtime_id": [6], "enabled": False},  # Disabled.
            {"control_type": "Button", "runtime_id": None, "enabled": True},  # No runtime_id.
            {"control_type": "Document", "runtime_id": [7], "enabled": True, "editable": True},  # Editable document.
        ]
        self.assertEqual(count_effective_controls(elements), 3)

    def test_empty_list_counts_zero(self):
        self.assertEqual(count_effective_controls([]), 0)


class WeakUiaWindowTests(unittest.TestCase):
    LARGE_WINDOW = {"process": "unknownapp.exe", "class_name": "SomeNativeClass",
                     "rect": [0, 0, 1000, 800]}
    SMALL_WINDOW = {"process": "unknownapp.exe", "class_name": "SomeNativeClass",
                     "rect": [0, 0, 100, 60]}
    ELECTRON_WINDOW = {"process": "myelectronapp.exe", "class_name": "Chrome_WidgetWin_1",
                        "rect": [0, 0, 1000, 800]}
    CHROME_WINDOW = {"process": "chrome.exe", "class_name": "Chrome_WidgetWin_1",
                      "rect": [0, 0, 1000, 800]}
    RICH_ELEMENTS = [{"control_type": "Button", "runtime_id": [i], "enabled": True} for i in range(5)]
    SPARSE_ELEMENTS = [{"control_type": "Button", "runtime_id": [1], "enabled": True}]

    def test_rich_uia_large_window_is_not_weak(self):
        self.assertFalse(weak_uia_window(self.LARGE_WINDOW, self.RICH_ELEMENTS))

    def test_sparse_uia_large_window_is_weak(self):
        self.assertTrue(weak_uia_window(self.LARGE_WINDOW, self.SPARSE_ELEMENTS))

    def test_sparse_uia_small_window_is_not_weak(self):
        # A small window naturally has few controls; do not flag it as weak UIA.
        self.assertFalse(weak_uia_window(self.SMALL_WINDOW, self.SPARSE_ELEMENTS))

    def test_known_electron_class_name_is_weak_even_with_no_elements_checked(self):
        self.assertTrue(weak_uia_window(self.ELECTRON_WINDOW, []))

    def test_chrome_itself_is_exempt_from_the_class_name_heuristic(self):
        # Chrome shares Chrome_WidgetWin_1 but has a rich UIA surface; only the node
        # count should apply to it, not the blanket Electron-class heuristic.
        self.assertFalse(weak_uia_window(self.CHROME_WINDOW, self.RICH_ELEMENTS))
        self.assertTrue(weak_uia_window(self.CHROME_WINDOW, self.SPARSE_ELEMENTS))

    def test_denylist_forces_weak_regardless_of_elements(self):
        self.assertTrue(weak_uia_window(self.LARGE_WINDOW, self.RICH_ELEMENTS, denylist=["unknownapp.exe"]))

    def test_allowlist_forces_healthy_regardless_of_elements(self):
        self.assertFalse(weak_uia_window(self.LARGE_WINDOW, self.SPARSE_ELEMENTS, allowlist=["unknownapp.exe"]))

    def test_allowlist_is_case_insensitive(self):
        self.assertFalse(weak_uia_window(self.LARGE_WINDOW, self.SPARSE_ELEMENTS, allowlist=["UnknownApp.EXE"]))


class RoiDiffTests(unittest.TestCase):
    def test_identical_captures_show_no_change(self):
        before = _png()
        after = _png()
        self.assertFalse(roi_changed(before, after, (10, 10, 60, 60)))
        self.assertTrue(no_visual_change(before, after, (10, 10, 60, 60)))

    def test_change_inside_roi_is_detected(self):
        before = _png((100, 100), (10, 10, 10))
        after = _png_with_patch((100, 100), (10, 10, 10), (20, 20, 40, 40), (250, 250, 250))
        self.assertTrue(roi_changed(before, after, (10, 10, 60, 60)))
        self.assertFalse(no_visual_change(before, after, (10, 10, 60, 60)))

    def test_change_outside_roi_is_ignored(self):
        before = _png((100, 100), (10, 10, 10))
        after = _png_with_patch((100, 100), (10, 10, 10), (80, 80, 100, 100), (250, 250, 250))
        self.assertFalse(roi_changed(before, after, (0, 0, 50, 50)))

    def test_mismatched_capture_sizes_are_treated_as_changed(self):
        before = _png((100, 100))
        after = _png((120, 100))
        self.assertTrue(roi_changed(before, after, (0, 0, 50, 50)))

    def test_degenerate_roi_is_treated_as_changed(self):
        before = _png()
        after = _png()
        self.assertTrue(roi_changed(before, after, (10, 10, 10, 10)))
        self.assertTrue(roi_changed(before, after, (20, 20, 5, 5)))

    def test_small_change_below_threshold_is_not_flagged(self):
        # A single-pixel difference should not cross the default 2% changed-pixel ratio.
        before = _png((100, 100), (10, 10, 10))
        after = _png_with_patch((100, 100), (10, 10, 10), (30, 30, 31, 31), (12, 12, 12))
        self.assertFalse(roi_changed(before, after, (0, 0, 100, 100)))


class ExpandRoiTests(unittest.TestCase):
    def test_expands_by_margin_ratio_and_clamps_to_bounds(self):
        roi = expand_roi((40, 40, 60, 60), (100, 100), margin_ratio=0.5)
        self.assertEqual(roi, (30, 30, 70, 70))

    def test_clamps_to_capture_bounds_near_the_edge(self):
        roi = expand_roi((0, 0, 10, 10), (100, 100), margin_ratio=0.5)
        self.assertEqual(roi[:2], (0, 0))

    def test_point_roi_is_centered_and_clamped(self):
        roi = point_roi(5, 5, (100, 100), half_edge=20)
        self.assertEqual(roi, (0, 0, 25, 25))
        roi = point_roi(50, 50, (100, 100), half_edge=20)
        self.assertEqual(roi, (30, 30, 70, 70))


class _SequenceObserver:
    """A minimal observer double exposing only .screenshot(hwnd), returning the next
    queued (png, metadata) pair on each call, or raising the queued exception."""

    def __init__(self, replies):
        self._replies = list(replies)

    def screenshot(self, hwnd):
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class _Flag:
    """A minimal stand-in for threading.Event, fixed at construction."""

    def __init__(self, set_: bool = False):
        self._set = set_

    def is_set(self):
        return self._set


_WINDOW = {"hwnd": 101, "rect": [0, 0, 64, 64], "dpi": 96}
_RICH_METADATA = {"rect": [0, 0, 64, 64], "width": 64, "height": 64, "dpi": 96}


def _make_desktop(replies) -> Desktop:
    with TemporaryDirectory() as folder:
        return Desktop(_SequenceObserver(replies), _Flag(False), _Flag(False), Path(folder) / "desktop-authorization.json")


class CaptureRoiBaselineTests(unittest.TestCase):
    def test_returns_none_when_metadata_lacks_dimensions(self):
        # Mirrors desktop_smoke.py's FixtureObserver, whose screenshot() metadata has
        # no width/height -- the integration must fail open to "no check", not raise.
        desktop = _make_desktop([(_png(), {"rect": [0, 0, 64, 64], "scope": "window_client"})])
        self.assertIsNone(desktop._capture_roi_baseline(_WINDOW, 32, 32))

    def test_returns_none_on_observation_error(self):
        desktop = _make_desktop([WindowsObservationError("capture_failed", "no frame")])
        self.assertIsNone(desktop._capture_roi_baseline(_WINDOW, 32, 32))

    def test_returns_none_on_os_error(self):
        desktop = _make_desktop([OSError("pipe broken")])
        self.assertIsNone(desktop._capture_roi_baseline(_WINDOW, 32, 32))

    def test_returns_baseline_with_capture_pixel_roi(self):
        desktop = _make_desktop([(_png((64, 64)), _RICH_METADATA)])
        baseline = desktop._capture_roi_baseline(_WINDOW, 32, 32)
        self.assertIsNotNone(baseline)
        _, metadata, roi = baseline
        self.assertEqual(metadata, _RICH_METADATA)
        self.assertEqual(len(roi), 4)
        left, top, right, bottom = roi
        self.assertTrue(left < 32 < right and top < 32 < bottom)


class VerifyRoiAfterActionTests(unittest.TestCase):
    def test_noop_when_baseline_is_none(self):
        desktop = _make_desktop([])  # No screenshot call should happen at all.
        self.assertIsNone(desktop._verify_roi_after_action(_WINDOW, None))

    def test_returns_false_when_region_is_identical(self):
        before = _png((64, 64), (20, 20, 20))
        after = _png((64, 64), (20, 20, 20))
        desktop = _make_desktop([(after, _RICH_METADATA)])
        baseline = (before, _RICH_METADATA, (22, 22, 42, 42))
        self.assertIs(desktop._verify_roi_after_action(_WINDOW, baseline), False)

    def test_returns_true_when_region_visibly_changed(self):
        before = _png((64, 64), (20, 20, 20))
        after = _png_with_patch((64, 64), (20, 20, 20), (25, 25, 40, 40), (240, 240, 240))
        desktop = _make_desktop([(after, _RICH_METADATA)])
        baseline = (before, _RICH_METADATA, (22, 22, 42, 42))
        self.assertIs(desktop._verify_roi_after_action(_WINDOW, baseline), True)

    def test_skips_when_geometry_changed_between_captures(self):
        before = _png((64, 64), (20, 20, 20))
        after = _png((64, 64), (20, 20, 20))
        changed_metadata = {**_RICH_METADATA, "rect": [0, 0, 128, 128]}
        desktop = _make_desktop([(after, changed_metadata)])
        baseline = (before, _RICH_METADATA, (22, 22, 42, 42))
        self.assertIsNone(desktop._verify_roi_after_action(_WINDOW, baseline))

    def test_returns_quietly_when_after_capture_fails(self):
        before = _png((64, 64), (20, 20, 20))
        desktop = _make_desktop([WindowsObservationError("capture_failed", "no frame")])
        baseline = (before, _RICH_METADATA, (22, 22, 42, 42))
        self.assertIsNone(desktop._verify_roi_after_action(_WINDOW, baseline))


class ClickRoiTests(unittest.TestCase):
    def setUp(self):
        self.desktop = _make_desktop([])
        self.window = {
            **WeakUiaWindowTests.LARGE_WINDOW, "hwnd": 101, "pid": 102, "title": "Fixture", "dpi": 96,
        }
        self.metadata = {**_RICH_METADATA, "rect": self.window["rect"], "scope": "window_client"}
        self.frame = _png((64, 64))
        self.grant = SimpleNamespace(window=self.window, observation=None, bundled_actions={"click"})
        self.desktop._grant = Mock(return_value=self.grant)
        self.desktop._mouse = Mock()
        self.desktop._wait_for_repaint = Mock(return_value=True)
        self.desktop.observer = self.observer = Mock(spec=WindowsObserver)
        self.observer.foreground_window.return_value = self.window
        self.observer.window_at.return_value = self.window
        self.observer.elements_at_point.return_value = []
        self.observer.screenshot.return_value = (self.frame, self.metadata)

    def observe(self, elements):
        self.observer.inspect_state.return_value = {"elements": elements}
        _, metadata = self.desktop.observe_window("lease")
        return metadata["observation"]

    def click(self, observation):
        result = self.desktop.click("lease", observation, 500, 400, coord_space="normalized_1000")
        self.assertIs(result["delivered"], True)
        self.assertIsNone(self.grant.observation)
        self.desktop._mouse.assert_called_once()
        self.observer.inspect_state.assert_called_once()
        return result

    def test_healthy_uia_observation_skips_roi_capture_and_wait(self):
        observation = self.observe(WeakUiaWindowTests.RICH_ELEMENTS)
        self.assertIs(self.grant.observation["weak_uia"], False)
        result = self.click(observation)
        self.assertNotIn("visual_change", result)
        self.assertNotIn("warning_code", result)
        self.assertEqual(self.observer.screenshot.call_count, 2)  # Observation and approval.
        self.desktop._wait_for_repaint.assert_not_called()

    def test_screenshot_only_observation_does_not_inherit_weak_uia(self):
        self.observe(WeakUiaWindowTests.SPARSE_ELEMENTS)
        _, metadata = self.desktop.observe_window("lease", include_text=False)
        self.assertNotIn("weak_uia", self.grant.observation)
        result = self.click(metadata["observation"])
        self.assertNotIn("visual_change", result)
        self.assertEqual(self.observer.screenshot.call_count, 3)
        self.desktop._wait_for_repaint.assert_not_called()

    def test_weak_uia_observation_returns_nonfatal_no_visual_change_warning(self):
        observation = self.observe(WeakUiaWindowTests.SPARSE_ELEMENTS)
        self.assertIs(self.grant.observation["weak_uia"], True)
        result = self.click(observation)
        self.assertIs(result["visual_change"], False)
        self.assertEqual(result["warning_code"], "no_visual_change")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["next_step"], "observe_window")
        self.assertIs(result["retryable"], False)
        self.assertIn("do not repeat it blindly", result["instruction"])
        self.assertEqual(self.observer.screenshot.call_count, 4)  # Includes the ROI pair.
        self.desktop._wait_for_repaint.assert_called_once_with()

    def test_weak_uia_observation_reports_change_in_capture_pixel_space(self):
        observation = self.observe(WeakUiaWindowTests.SPARSE_ELEMENTS)
        changed = _png_with_patch((64, 64), (10, 10, 10), (28, 28, 37, 37), (240, 240, 240))
        self.observer.screenshot.side_effect = [(self.frame, self.metadata)] * 2 + [(changed, self.metadata)]
        result = self.click(observation)
        self.assertIs(result["visual_change"], True)
        self.assertNotIn("warning_code", result)

    def test_interrupted_repaint_skips_the_after_capture(self):
        observation = self.observe(WeakUiaWindowTests.SPARSE_ELEMENTS)
        self.desktop._wait_for_repaint.return_value = False
        result = self.click(observation)
        self.assertNotIn("visual_change", result)
        self.assertEqual(self.observer.screenshot.call_count, 3)


class WaitForRepaintTests(unittest.TestCase):
    def test_returns_promptly_when_already_stopped(self):
        with TemporaryDirectory() as folder:
            desktop = Desktop(
                _SequenceObserver([]), _Flag(True), _Flag(False), Path(folder) / "desktop-authorization.json",
            )
        started = time.monotonic()
        self.assertFalse(desktop._wait_for_repaint())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, _ROI_REPAINT_WAIT_SECONDS / 2)

    def test_returns_promptly_when_cancelled(self):
        with TemporaryDirectory() as folder:
            desktop = Desktop(
                _SequenceObserver([]), _Flag(False), _Flag(True), Path(folder) / "desktop-authorization.json",
            )
        started = time.monotonic()
        self.assertFalse(desktop._wait_for_repaint())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, _ROI_REPAINT_WAIT_SECONDS / 2)

    def test_waits_approximately_the_full_interval_when_not_interrupted(self):
        desktop = _make_desktop([])
        started = time.monotonic()
        self.assertTrue(desktop._wait_for_repaint())
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, _ROI_REPAINT_WAIT_SECONDS * 0.8)


if __name__ == "__main__":
    unittest.main()
