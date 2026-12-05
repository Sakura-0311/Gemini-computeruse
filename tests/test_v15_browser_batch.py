"""Unit coverage for the controlled browser batch circuit breaker (Phase 2.2)."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from gemini_computer_use.browser import BrowserError
from gemini_computer_use.core import Controls
from gemini_computer_use.browser_host_client import HostedBrowser, select_browser


def _controls(browser):
    controls = SimpleNamespace(
        scoped_browser=lambda lease: browser,
        browser_action=Mock(return_value={"ok": True}),
        browser_snapshot=Mock(return_value={"snapshot_id": "fresh-snapshot", "url": "https://example.com/x"}),
        _browser_wait=Mock(return_value={"matched": True, "text": "ready"}),
        browser_url=Mock(),
        browser_write=Mock(),
        desktop=SimpleNamespace(require_running=Mock()),
    )
    controls._browser_batch_gate = lambda target, sid, ref: Controls._browser_batch_gate(controls, target, sid, ref)
    return controls


class BrowserBatchTests(TestCase):
    def test_batch_completes_all_steps_and_returns_a_fresh_snapshot(self):
        browser = SimpleNamespace(ref_name=Mock(return_value="Query"))
        controls = _controls(browser)
        steps = [
            {"action": "type", "element_ref": "e1", "text": "keyword"},
            {"action": "click", "element_ref": "e2"},
            {"action": "navigate", "url": "https://example.com/x"},
            {"action": "wait_for", "text": "ready", "timeout_ms": 500},
            {"action": "snapshot"},
        ]
        result = Controls.browser_batch(controls, "lease", "sid", steps)
        self.assertIsNone(result["failed_index"])
        self.assertEqual([step["action"] for step in result["completed_steps"]],
                         ["type", "click", "navigate", "wait_for", "snapshot"])
        self.assertEqual(result["snapshot"]["snapshot_id"], "fresh-snapshot")
        self.assertEqual(controls.browser_action.call_count, 3)

    def test_batch_stops_at_first_failure_and_never_retries_a_write(self):
        browser = SimpleNamespace(ref_name=Mock(return_value="Query"))
        controls = _controls(browser)
        controls.browser_action.side_effect = [
            {"ok": True},
            BrowserError("The element reference is gone.", code="browser_target_missing"),
            {"ok": True},
        ]
        steps = [
            {"action": "type", "element_ref": "e1", "text": "first"},
            {"action": "click", "element_ref": "e2"},
            {"action": "type", "element_ref": "e3", "text": "must not run"},
        ]
        result = Controls.browser_batch(controls, "lease", "sid", steps)
        self.assertEqual(result["failed_index"], 1)
        self.assertEqual(result["reason"]["code"], "browser_target_missing")
        self.assertEqual(len(result["completed_steps"]), 1)
        self.assertEqual(controls.browser_action.call_count, 2)

    def test_batch_blocks_high_risk_reference_before_dispatch(self):
        browser = SimpleNamespace(ref_name=Mock(return_value="Delete all records"))
        controls = _controls(browser)
        steps = [{"action": "click", "element_ref": "e4"}]
        result = Controls.browser_batch(controls, "lease", "sid", steps)
        self.assertEqual(result["failed_index"], 0)
        self.assertEqual(result["reason"]["code"], "browser_batch_blocked")
        controls.browser_action.assert_not_called()

    def test_batch_rejects_more_than_eight_steps(self):
        controls = _controls(SimpleNamespace(ref_name=Mock(return_value="Query")))
        steps = [{"action": "snapshot"}] * 9
        with self.assertRaises(BrowserError) as oversized:
            Controls.browser_batch(controls, "lease", "sid", steps)
        self.assertEqual(oversized.exception.code, "browser_batch_invalid")
        controls.browser_snapshot.assert_not_called()

    def test_navigation_invalidates_refs_even_after_a_new_snapshot(self):
        for read_snapshot in (False, True):
            with self.subTest(read_snapshot=read_snapshot):
                browser = SimpleNamespace(ref_name=Mock(return_value="Different control"))
                controls = _controls(browser)
                steps = [{"action": "navigate", "url": "https://example.com/new"}]
                if read_snapshot:
                    steps.append({"action": "snapshot"})
                steps.append({"action": "click", "element_ref": "e1"})
                result = Controls.browser_batch(controls, "lease", "old-sid", steps)
                self.assertEqual(result["failed_index"], len(steps) - 1)
                self.assertEqual(result["reason"]["code"], "browser_ref_stale")
                browser.ref_name.assert_not_called()
                self.assertEqual(controls.browser_action.call_count, 1)

    def test_ref_requires_snapshot_before_any_step_is_dispatched(self):
        controls = _controls(SimpleNamespace())
        steps = [{"action": "navigate", "url": "https://example.com/new"},
                 {"action": "click", "element_ref": "e1"}]
        with self.assertRaisesRegex(BrowserError, "snapshot_id"):
            Controls.browser_batch(controls, "lease", None, steps)
        controls.browser_action.assert_not_called()

    def test_navigate_requires_url(self):
        controls = _controls(SimpleNamespace())
        result = Controls.browser_batch(controls, "lease", None, [{"action": "navigate"}])
        self.assertEqual(result["reason"]["code"], "browser_batch_invalid")
        controls.browser_action.assert_not_called()

    def test_unknown_action_stops_without_recording_success_or_reading_again(self):
        for unknown in (
            {"outcome": "unknown", "watchdog": [{"event": "dialog"}]},
            BrowserError("Host timed out.", code="browser_host_timeout", outcome_unknown=True),
        ):
            with self.subTest(unknown=unknown):
                controls = _controls(SimpleNamespace())
                controls.browser_action.side_effect = [unknown]
                result = Controls.browser_batch(controls, "lease", None, [
                    {"action": "navigate", "url": "https://example.com/new"}, {"action": "snapshot"},
                ])
                self.assertEqual(result["outcome"], "unknown")
                self.assertEqual(result["failed_index"], 0)
                self.assertEqual(result["completed_steps"], [])
                self.assertEqual(controls.browser_action.call_count, 1)
                controls.browser_snapshot.assert_not_called()

    def test_text_wait_in_default_subprocess_then_snapshot_and_failure_short_circuit(self):
        browser = select_browser({}, ["example.com"])
        self.assertIsInstance(browser, HostedBrowser)
        browser._stub = True
        controls = _controls(browser)
        controls._browser_wait = lambda *args: Controls._browser_wait(controls, *args)
        try:
            browser.start()
            result = Controls.browser_batch(controls, "lease", None, [
                {"action": "wait_for", "text": "ready", "timeout_ms": 1000},
                {"action": "wait_for", "text": "gone", "state": "disappear", "timeout_ms": 1000},
                {"action": "snapshot"},
                {"action": "wait_for", "text": "never", "timeout_ms": 100},
                {"action": "scroll", "delta_y": 10},
            ])
            self.assertEqual(result["failed_index"], 3)
            self.assertEqual(result["reason"]["code"], "browser_batch_timeout")
            self.assertEqual([step["action"] for step in result["completed_steps"]],
                             ["wait_for", "wait_for", "snapshot"])
            self.assertGreaterEqual(controls.desktop.require_running.call_count, 6)
            controls.browser_action.assert_not_called()
        finally:
            browser.close()
