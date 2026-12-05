"""Phase 2.4 groundwork: the prompt-free browser start switch in policy.json."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from gemini_computer_use.core import Controls
from gemini_computer_use.desktop import ActionRejected
from gemini_computer_use.local_policy import load_local_policy
from gemini_computer_use.state import LocalState


def write_policy(folder, **extra):
    data = {
        "version": 1,
        "local_approval_mode": "policy_auto",
        "auto_approve_processes": [],
        "session_grant_for_unknown_process": True,
        "allowed_write_dirs": [],
    }
    data.update(extra)
    path = Path(folder) / "policy.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_authorization(folder, actions=("browser_start",)):
    data = {
        "mode": "duration", "minutes": 30, "revision": "policy-test",
        "permission_mode": "custom", "bundled_actions": list(actions),
    }
    (Path(folder) / "desktop-authorization.json").write_text(json.dumps(data), encoding="utf-8")


class PromptFreeStartTests(unittest.TestCase):
    def controls(self, folder, hosts=("example.com",)):
        state = LocalState(Path(folder))
        state.config.update(browser_allowed_hosts=list(hosts))
        return state, Controls(state)

    def start(self, controls):
        with patch.object(controls.browser, "start", return_value={"state": "ready"}):
            return controls.start_browser()

    def test_policy_without_the_new_keys_keeps_the_prompt(self):
        with TemporaryDirectory() as folder:
            path = write_policy(folder)
            self.assertFalse(load_local_policy(path).auto_approve_browser_start)
            _, controls = self.controls(folder)
            try:
                with (patch.object(controls.desktop, "authorize_mcp_action", return_value="task") as approve,
                      patch.object(controls.desktop, "auto_authorize_mcp_action") as automatic,
                      patch.object(controls.browser, "start", return_value={"state": "ready"})):
                    result = controls.start_browser()
                approve.assert_called_once()
                automatic.assert_not_called()
                self.assertEqual(result["desktop_session"], "task")
            finally:
                controls.shutdown()

    def test_whitelisted_hosts_start_without_a_prompt_and_leave_an_audit_trail(self):
        with TemporaryDirectory() as folder:
            write_policy(
                folder, auto_approve_browser_start=True,
                browser_allowed_domains=["example.com", "docs.example.com"],
            )
            write_authorization(folder)
            _, controls = self.controls(folder)
            try:
                with (patch.object(controls.desktop, "authorize_mcp_action") as approve,
                      patch.object(controls.browser, "start", return_value={"state": "ready"})):
                    result = controls.start_browser()
                approve.assert_not_called()
                self.assertTrue(result["lease"])
                self.assertTrue(result["desktop_session"])
                events = controls.state.recent_audit(10)
                marker = [event for event in events if event["tool"] == "auto_approved_browser_start"]
                self.assertEqual(len(marker), 1)
                self.assertEqual(marker[0]["result"], "no_prompt")
                self.assertEqual(marker[0]["detail"], "example.com")
            finally:
                controls.shutdown()

    def test_a_host_outside_the_whitelist_keeps_the_prompt(self):
        with TemporaryDirectory() as folder:
            write_policy(folder, auto_approve_browser_start=True, browser_allowed_domains=["docs.example.com"])
            write_authorization(folder)
            _, controls = self.controls(folder)
            try:
                with (patch.object(controls.desktop, "authorize_mcp_action", return_value="task") as approve,
                      patch.object(controls.desktop, "auto_authorize_mcp_action") as automatic,
                      patch.object(controls.browser, "start", return_value={"state": "ready"})):
                    controls.start_browser()
                approve.assert_called_once()
                automatic.assert_not_called()
            finally:
                controls.shutdown()

    def test_malformed_entries_force_the_switch_off(self):
        with TemporaryDirectory() as folder:
            for domains in (["https://example.com/app"], ["*.example.com"], ["example.com:443"], [7], "example.com"):
                path = write_policy(folder, auto_approve_browser_start=True, browser_allowed_domains=domains)
                policy = load_local_policy(path)
                self.assertFalse(policy.auto_approve_browser_start, domains)
                self.assertFalse(policy.auto_approves_browser_start(["example.com"]), domains)

    def test_the_switch_cannot_widen_a_scope_that_excludes_browser_start(self):
        with TemporaryDirectory() as folder:
            write_policy(folder, auto_approve_browser_start=True, browser_allowed_domains=["example.com"])
            write_authorization(folder, actions=())
            _, controls = self.controls(folder)
            try:
                with (patch.object(controls.browser, "start") as start,
                      self.assertRaises(ActionRejected) as caught):
                    controls.start_browser()
                self.assertEqual(caught.exception.code, "auto_approval_unavailable")
                start.assert_not_called()
            finally:
                controls.shutdown()

    def test_other_actions_still_ask_for_approval_after_a_prompt_free_start(self):
        with TemporaryDirectory() as folder:
            write_policy(folder, auto_approve_browser_start=True, browser_allowed_domains=["example.com"])
            write_authorization(folder, actions=("browser_start",))
            _, controls = self.controls(folder)
            try:
                with patch.object(controls.browser, "start", return_value={"state": "ready"}):
                    session = controls.start_browser()["desktop_session"]
                asked = Mock()
                controls.desktop.authorize_mcp_action(
                    session, "browser_download", "下载 HTTPS 文件", "example.com",
                    "https://example.com/report.csv", approval=asked,
                )
                asked.assert_called_once()
                asked.reset_mock()
                controls.desktop.authorize_mcp_action(
                    session, "browser_start", "启动隔离浏览器", "独立 Chromium", "无界面运行", approval=asked,
                )
                asked.assert_not_called()
            finally:
                controls.shutdown()


if __name__ == "__main__":
    unittest.main()
