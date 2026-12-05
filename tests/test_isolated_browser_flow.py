from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from desktop_smoke import use_fixture_observer
from gemini_computer_use.browser import BrowserError, IsolatedBrowser
from gemini_computer_use.core import Controls, ExecutionError, client_generation
from gemini_computer_use.desktop_auth import ClientScope, DesktopAuthorizationError
from gemini_computer_use.input_devices import ActionRejected
from gemini_computer_use.state import LocalState
from test_v15_phase24_policy import write_authorization, write_policy


URL = "https://example.com/page"
SNAPSHOT = {"snapshot_id": "new-snapshot", "elements": [{"element_ref": "e1"}],
            "accessibility_tree": '- button "Continue"'}


class IsolatedBrowserFlowTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.folder = folder
        write_authorization(folder, actions=("browser_start",))
        state = LocalState(folder)
        state.config.update(browser_allowed_hosts=["example.com"], browser_headless=True)
        self.controls = Controls(state)
        self.addCleanup(self.controls.shutdown)
        self.observer = use_fixture_observer(self.controls)
        self.desktop = self.controls.desktop
        self.desktop.transport = "legacy-fixture"
        self.approve = self.enterContext(patch.object(self.desktop, "approve"))
        self.grants = self.desktop.authorizations
        self.browser = Mock(spec=IsolatedBrowser)
        self.controls.browser = self.browser
        self.browser.default_headless = True
        self.browser.upstream_proxy = None
        self.browser.running = False
        self.browser.start.side_effect = self.start_fixture
        self.browser.close.side_effect = self.close_fixture
        self.browser.navigate.return_value = {"url": URL}
        self.browser.watchdog_result.return_value = []
        self.browser.snapshot.return_value = SNAPSHOT
        policy_browser = IsolatedBrowser(["example.com"])
        self.browser.validate_navigation.side_effect = lambda url: policy_browser._location(Mock(url=url))

    def start_fixture(self, _profile):
        self.browser.running = True
        return {"state": "ready"}

    def close_fixture(self):
        self.browser.running = False
        return {"state": "closed"}

    def issue_window(self, task, transport=None):
        return self.grants.issue(
            self.observer.editor, transport or self.desktop.transport, task, self.grants.policy(),
        )

    def assert_browser_released(self):
        self.assertFalse(self.browser.running)
        self.assertIsNone(self.controls.browser_grant)
        self.assertIsNone(self.controls.browser_session)
        self.assertIsNone(self.controls.browser_transport)

    def test_default_start_and_navigate_keep_their_legacy_shapes_and_calls(self):
        started = self.controls.start_browser()
        self.assertEqual(set(started), {"lease", "desktop_session", "profile", "profile_name", "visible", "state"})
        self.browser.start.assert_called_once_with(None)
        self.browser.navigate.assert_not_called()
        self.assertEqual(self.controls.browser_navigate(started["lease"], URL, False, False), {"url": URL})
        self.browser.snapshot.assert_not_called()

    def test_start_with_url_alone_or_compact_snapshot(self):
        for include in (False, True):
            with self.subTest(include_snapshot=include):
                started = self.controls.start_browser(url=URL, include_snapshot=include)
                self.assertEqual(started["navigation"], {"url": URL})
                if include:
                    self.assertEqual(started["snapshot"], {key: SNAPSHOT[key] for key in ("snapshot_id", "elements")})
                else:
                    self.assertNotIn("snapshot", started)
                    self.browser.snapshot.assert_not_called()
                self.controls.end_session(started["desktop_session"])
        self.assertEqual(self.browser.snapshot.call_count, 1)

    def test_snapshot_without_url_is_rejected_before_approval_and_start(self):
        with self.assertRaisesRegex(BrowserError, "Supply url"):
            self.controls.start_browser(include_snapshot=True)
        self.browser.start.assert_not_called()
        self.approve.assert_not_called()

    def test_combined_start_rollback_preserves_only_preexisting_tasks_and_windows(self):
        faults = ("start", "navigation denied", "navigation timeout", "watchdog", "snapshot", "cancel")
        for mode in ("new", "explicit", "implicit"):
            for fault in faults:
                with self.subTest(task=mode, fault=fault):
                    old = self.issue_window("old-task") if mode != "new" else None
                    self.browser.reset_mock(side_effect=False, return_value=False)
                    self.exercise_start_failure(fault, "old-task" if mode == "explicit" else None)
                    self.assert_browser_released()
                    self.browser.close.assert_called_once()
                    self.assertEqual(set(self.grants.task_grants), {"old-task"} if old else set())
                    if old:
                        self.assertIs(self.grants.valid(old.token, self.desktop.transport), old)
                        self.desktop.end_session("old-task")

    def exercise_start_failure(self, fault, requested):
        start = self.start_fixture
        navigate = lambda _url: {"url": URL}
        watchdog = []
        snapshot = SNAPSHOT
        expected = None

        def reject(*_args):
            if fault == "cancel":
                self.controls.cancelled.global_event.set()
                return {"url": URL}
            raise expected

        if fault == "start":
            expected = BrowserError("startup failed")
            start = self.fail_after_launch
        elif fault == "navigation denied":
            expected = BrowserError("redirect rejected")
            navigate = reject
        elif fault == "navigation timeout":
            expected = BrowserError("host timeout", code="browser_host_timeout", outcome_unknown=True)
            navigate = reject
        elif fault == "watchdog":
            watchdog = [{"event": "dialog", "status": "dismissed"}]
        elif fault == "snapshot":
            snapshot = {**SNAPSHOT, "snapshot_id": None}
        elif fault == "cancel":
            navigate = reject

        self.browser.start.side_effect = start
        self.browser.navigate.side_effect = navigate
        self.browser.watchdog_result.return_value = watchdog
        self.browser.snapshot.return_value = snapshot
        try:
            if fault == "watchdog":
                response = self.controls.start_browser(requested, url=URL, include_snapshot=True)
                self.assertEqual(response["outcome"], "unknown")
                self.assertNotIn("lease", response)
                self.browser.snapshot.assert_not_called()
            else:
                error_type = ActionRejected if fault == "cancel" else BrowserError
                with self.assertRaises(error_type) as caught:
                    self.controls.start_browser(requested, url=URL, include_snapshot=True)
                if expected and fault != "start":
                    self.assertIs(caught.exception, expected)
            self.assertLessEqual(self.browser.navigate.call_count, 1)
        finally:
            self.controls.cancelled.global_event.clear()

    def fail_after_launch(self, profile):
        self.start_fixture(profile)
        raise BrowserError("startup failed")

    def test_prompt_free_start_also_revokes_its_new_task_on_failure(self):
        write_policy(self.folder, auto_approve_browser_start=True, browser_allowed_domains=["example.com"])
        self.browser.start.side_effect = self.fail_after_launch
        with self.assertRaisesRegex(BrowserError, "startup failed"):
            self.controls.start_browser(url=URL)
        self.approve.assert_not_called()
        self.assertEqual(self.grants.task_grants, {})
        self.assert_browser_released()

    def test_cancellation_before_dispatcher_returns_rolls_back_successful_start(self):
        cancel = Event()

        def cancel_after_start():
            self.controls.start_browser(url=URL, include_snapshot=True)
            cancel.set()

        with self.assertRaisesRegex(ExecutionError, "action_outcome_unknown"):
            self.controls._run("browser_isolated_start", "L2", cancel_after_start, (),
                               self.desktop.transport, None, None, cancel)
        self.assert_browser_released()
        self.assertEqual(self.grants.task_grants, {})

    def test_cleanup_error_is_logged_without_replacing_navigation_error(self):
        self.browser.navigate.side_effect = BrowserError("navigation failed")
        self.browser.close.side_effect = OSError("close failed")
        with self.assertLogs("gemini_computer_use.core", "WARNING"):
            with self.assertRaisesRegex(BrowserError, "navigation failed"):
                self.controls.start_browser(url=URL)
        self.assertIsNone(self.controls.browser_grant)
        self.assertEqual(self.grants.task_grants, {})
        self.browser.close.side_effect = self.close_fixture

    def test_navigate_snapshot_and_delta_can_be_requested_together(self):
        lease = self.controls.start_browser()["lease"]
        self.browser.delta_state.return_value = {}
        result = self.controls.browser_navigate(lease, URL, True, True)
        self.assertEqual(result["snapshot"], SNAPSHOT)
        self.assertIn("delta", result)
        self.browser.delta_state.assert_called()

    def test_navigate_snapshot_failure_retains_navigation_and_browser(self):
        lease = self.controls.start_browser()["lease"]
        self.browser.snapshot.side_effect = BrowserError("no page tree", code="page_tree_unavailable")
        result = self.controls.browser_navigate(lease, URL, False, True)
        self.assertEqual(result, {"url": URL, "snapshot_error": {
            "code": "page_tree_unavailable", "message": "no page tree",
        }})
        self.assertIs(self.controls.scoped_browser(lease), self.browser)

    def test_navigate_watchdog_unknown_skips_snapshot_and_does_not_retry(self):
        lease = self.controls.start_browser()["lease"]
        self.browser.watchdog_result.return_value = [{"event": "download"}]
        result = self.controls.browser_navigate(lease, URL, False, True)
        self.assertEqual(result["outcome"], "unknown")
        self.browser.navigate.assert_called_once_with(URL)
        self.browser.snapshot.assert_not_called()

    def test_navigation_gates_apply_to_all_three_entry_points(self):
        for entry in ("start", "navigate", "batch"):
            for gate in ("http", "domain", "redirect", "approval", "paused", "revoked"):
                with self.subTest(entry=entry, gate=gate):
                    self.check_navigation_gate(entry, gate)

    def check_navigation_gate(self, entry, gate):
        client = ClientScope("fixture", client_generation("fixture-token"))
        self.desktop.transport = client
        self.browser.reset_mock()
        self.approve.reset_mock()
        self.approve.side_effect = None
        url = {"http": "http://example.com/", "domain": "https://outside.example/"}.get(gate, URL)

        def deny_navigation(_action, target, _details, **_kwargs):
            if target != "example.com":
                return
            if gate == "approval":
                raise ActionRejected("navigation declined")
            if gate == "paused":
                self.controls.paused.set()
            if gate == "revoked":
                token.return_value = None

        with patch.object(self.controls.state, "client_token", return_value="fixture-token") as token:
            lease = self.controls.start_browser()["lease"] if entry != "start" else None
            self.approve.side_effect = deny_navigation
            if gate == "redirect":
                self.browser.navigate.side_effect = BrowserError("redirect blocked")
            try:
                if entry == "batch":
                    result = self.controls.browser_batch(lease, None, [
                        {"action": "navigate", "url": url}, {"action": "wait_for", "text": "never"},
                    ])
                    self.assertEqual(result["failed_index"], 0)
                    self.assertEqual(result["completed_steps"], [])
                    self.browser.text_matches.assert_not_called()
                else:
                    with self.assertRaises((BrowserError, ActionRejected, DesktopAuthorizationError)):
                        if entry == "start":
                            self.controls.start_browser(url=url, include_snapshot=True)
                        else:
                            self.controls.browser_navigate(lease, url, False, True)
                self.assertEqual(self.browser.navigate.call_count, int(gate == "redirect"))
                if entry != "batch":
                    self.browser.snapshot.assert_not_called()
            finally:
                self.approve.side_effect = None
                self.browser.navigate.side_effect = None
                self.controls.paused.clear()
                token.return_value = "fixture-token"
                if lease:
                    self.controls.end_session(self.controls.browser_session)
                self.desktop.transport = "legacy-fixture"

    def test_end_valid_owned_task_closes_browser_and_revokes_window(self):
        lease = self.issue_window("task")
        self.controls.start_browser("task")
        self.assertEqual(self.controls.end_session("task"), {"revoked_windows": 1})
        self.browser.close.assert_called_once()
        self.assert_browser_released()
        with self.assertRaises(DesktopAuthorizationError):
            self.grants.valid(lease.token, self.desktop.transport)

    def test_end_rejects_wrong_client_expired_or_revoked_task(self):
        for failure in ("wrong client", "expired", "revoked"):
            with self.subTest(failure=failure):
                self.controls.start_browser()
                task = self.controls.browser_session
                if failure == "wrong client":
                    self.desktop.transport = "another-client"
                elif failure == "expired":
                    self.grants.task_grants[task].expires_at = 0
                else:
                    self.desktop.end_session(task)
                with self.assertRaises(DesktopAuthorizationError):
                    self.controls.end_session(task)
                self.assertTrue(self.browser.running)
                self.desktop.transport = "legacy-fixture"
                self.controls._release_browser()

    def test_ending_another_valid_task_keeps_browser_and_its_windows(self):
        window = self.issue_window("owner")
        self.issue_window("other")
        self.controls.start_browser("owner")
        self.assertEqual(self.controls.end_session("other"), {"revoked_windows": 1})
        self.browser.close.assert_not_called()
        self.assertTrue(self.browser.running)
        self.assertIs(self.grants.valid(window.token, self.desktop.transport), window)
