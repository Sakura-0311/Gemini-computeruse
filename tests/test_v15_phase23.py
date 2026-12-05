"""Phase 2.3: named persistent browser profiles and the human-takeover loop."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from gemini_computer_use.browser import BrowserError, IsolatedBrowser
from gemini_computer_use.core import Controls, client_generation
from gemini_computer_use.desktop import ActionRejected
from gemini_computer_use.desktop_auth import ClientScope
from gemini_computer_use.state import LocalState


class FakePage:
    def __init__(self, url="https://example.com/"):
        self.url = url
        self.brought_forward = 0

    def is_closed(self):
        return False

    def bring_to_front(self):
        self.brought_forward += 1

    def goto(self, url, wait_until="domcontentloaded"):
        self.url = url
        return type("Reply", (), {"status": 200})()


def running_browser():
    browser = IsolatedBrowser(["example.com"])
    browser._context = object()
    browser._page = FakePage()
    return browser


class HandoffTests(unittest.TestCase):
    def test_handoff_pauses_scripted_actions_then_resumes(self):
        browser = running_browser()
        request = browser.begin_handoff("2fa")
        self.assertEqual(request["status"], "waiting_for_user")
        self.assertTrue(browser.handoff_pending)
        self.assertEqual(browser._page.brought_forward, 1)

        with self.assertRaises(BrowserError) as caught:
            browser.navigate("https://example.com/blocked")
        self.assertEqual(caught.exception.code, "handoff_active")

        resumed = browser.finish_handoff()
        self.assertEqual(resumed["status"], "resumed")
        self.assertGreaterEqual(resumed["waited_ms"], 0)
        self.assertFalse(browser.handoff_pending)
        self.assertEqual(browser.navigate("https://example.com/after")["url"], "https://example.com/after")

    def test_resume_without_a_pending_request_is_rejected(self):
        browser = running_browser()
        with self.assertRaises(BrowserError) as caught:
            browser.finish_handoff()
        self.assertEqual(caught.exception.code, "handoff_not_pending")

    def test_expired_handoff_no_longer_blocks_actions(self):
        browser = running_browser()
        browser.begin_handoff("captcha")
        browser._handoff["since"] -= browser.HANDOFF_TIMEOUT_SECONDS + 5
        self.assertFalse(browser.handoff_pending)
        self.assertEqual(browser.navigate("https://example.com/late")["url"], "https://example.com/late")

    def test_core_handoff_returns_a_fresh_snapshot_on_resume(self):
        with TemporaryDirectory() as folder:
            controls = Controls(LocalState(Path(folder)))
            browser = Mock()
            browser.begin_handoff.return_value = {"status": "waiting_for_user", "url": "https://example.com/"}
            browser.finish_handoff.return_value = {"status": "resumed", "waited_ms": 12}
            try:
                with (patch.object(Controls, "scoped_browser", return_value=browser),
                      patch.object(Controls, "browser_snapshot", return_value={"snapshot_id": "snap-2"})):
                    paused = controls.browser_handoff("lease", False, "2fa")
                    self.assertTrue(paused["paused"])
                    browser.begin_handoff.assert_called_once_with("2fa")
                    resumed = controls.browser_handoff("lease", True)
                self.assertFalse(resumed["paused"])
                self.assertEqual(resumed["snapshot"], {"snapshot_id": "snap-2"})
            finally:
                controls.shutdown()


class NamedProfileTests(unittest.TestCase):
    def controls(self, folder):
        state = LocalState(Path(folder))
        state.config.update(browser_allowed_hosts=["example.com"], enable_persistent_browser_profiles=True)
        return state, Controls(state)

    def test_profile_name_requires_the_persistent_profile(self):
        with TemporaryDirectory() as folder:
            _, controls = self.controls(folder)
            try:
                with self.assertRaises(ActionRejected) as caught:
                    controls.start_browser(profile_name="work")
                self.assertEqual(caught.exception.code, "profile_name_requires_persistent")
            finally:
                controls.shutdown()

    def test_invalid_profile_name_is_rejected_before_launch(self):
        with TemporaryDirectory() as folder:
            _, controls = self.controls(folder)
            try:
                with (patch.object(controls.browser, "start") as start,
                      self.assertRaises(ActionRejected) as caught):
                    controls.start_browser(profile="persistent_isolated", profile_name="Bad Name")
                self.assertEqual(caught.exception.code, "invalid_profile_name")
                start.assert_not_called()
            finally:
                controls.shutdown()

    def test_named_profiles_keep_separate_directories_per_workflow(self):
        with TemporaryDirectory() as folder:
            state, controls = self.controls(folder)
            token = state.provision_client_token("gemini-windows")
            controls.desktop.transport = ClientScope("gemini-windows", client_generation(token))
            paths = []
            try:
                with (patch.object(controls.browser, "start", return_value={"state": "ready"}) as start,
                      patch.object(controls.desktop, "authorize_mcp_action", return_value="task")):
                    for name in ("work_docs", "test_env", "work_docs"):
                        controls.browser_grant = None
                        result = controls.start_browser(profile="persistent_isolated", profile_name=name)
                        self.assertEqual(result["profile_name"], name)
                        paths.append(start.call_args.args[0])
                self.assertEqual([item.name for item in paths], ["named-work_docs", "named-test_env", "named-work_docs"])
                self.assertNotEqual(paths[0], paths[1])
                self.assertEqual(paths[0], paths[2])
                self.assertTrue(all(item.parent.parent.name == "browser-profiles" for item in paths))
            finally:
                controls.shutdown()

    def test_unnamed_persistent_profile_keeps_the_client_directory(self):
        with TemporaryDirectory() as folder:
            state, controls = self.controls(folder)
            token = state.provision_client_token("gemini-windows")
            controls.desktop.transport = ClientScope("gemini-windows", client_generation(token))
            try:
                with (patch.object(controls.browser, "start", return_value={"state": "ready"}) as start,
                      patch.object(controls.desktop, "authorize_mcp_action", return_value="task")):
                    result = controls.start_browser(profile="persistent_isolated")
                    path = start.call_args.args[0]
                self.assertIsNone(result["profile_name"])
                self.assertRegex(path.name, r"^[0-9a-f]{64}$")
            finally:
                controls.shutdown()


if __name__ == "__main__":
    unittest.main()
