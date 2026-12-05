import json
from pathlib import Path
import time
from unittest import TestCase
from unittest.mock import Mock, PropertyMock, patch

from gemini_computer_use.browser import BrowserError, IsolatedBrowser
from gemini_computer_use.browser_executor import BrowserExecutors, IsolatedLease
from gemini_computer_use.browser_routing import BrowserRoutes
from gemini_computer_use.core import Controls
from gemini_computer_use.recovery import recovery_text
from gemini_computer_use.tab_bridge import RealTabBridge
from gemini_computer_use.tab_leases import TabError


ORIGIN = "https://example.com"


def paired():
    bridge = RealTabBridge([ORIGIN], Path("unused"))
    key = bridge.leases.offer("task", "client", "window", ORIGIN, time.monotonic() + 60, "transport")
    lease = bridge.leases.claim(key, "connection", 17, ORIGIN, "first-document")
    return bridge, lease


def recovery(code):
    lines = recovery_text(code, "redacted", tool="browser_isolated_navigate").splitlines()
    return json.loads(next(line.removeprefix("Recovery: ") for line in lines if line.startswith("Recovery: ")))


class BrowserTracks(TestCase):
    def test_kind_and_owner_are_server_records(self):
        _, tab = paired()
        isolated, real = object(), object()
        executors = BrowserExecutors(isolated, real)
        self.assertIs(executors.resolve(tab, tab.token, "client"), real)
        self.assertIs(executors.resolve(IsolatedLease("old", "task", "client"), "old", "client"), isolated)
        self.assertIsNone(executors.resolve(tab, tab.token, "different"))
        self.assertIsNone(executors.resolve(tab, "isolated", "client"))

    def test_same_origin_preserves_lease_and_rejects_old_snapshot(self):
        bridge, lease = paired()
        with patch.object(bridge, "rpc", return_value={
            "title": "Sample", "elements": [{"element_ref": "e1", "role": "button", "name": "Expand"}]
        }):
            snapshot = bridge.snapshot(lease)
        bridge.message("connection", {"type": "document_lost", "tab": 17, "origin": ORIGIN})
        self.assertIsNone(bridge.leases.current().document)
        bridge.message("connection", {
            "type": "document_ready", "tab": 17, "origin": ORIGIN, "document": "new-document",
        })
        new = bridge.leases.current()
        self.assertEqual((new.token, new.tab, new.origin), (lease.token, lease.tab, lease.origin))
        self.assertGreater(new.generation, lease.generation)
        with self.assertRaisesRegex(TabError, "stale_observation"):
            bridge.check_snapshot(new, snapshot["snapshot_id"], "e1")
        hint = recovery_text("stale_observation", "stale", tool="browser_real_tab_click")
        self.assertIn('"next":"browser_real_tab_snapshot"', hint)

    def test_cross_origin_and_other_session_cannot_reuse_lease(self):
        bridge, lease = paired()
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            bridge.leases.owned(lease.token, "client", "other")
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            bridge.leases.document_changed("connection", 17, "https://other.example")
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            bridge.leases.current()

    def test_owned_native_dialog_pauses_until_explicit_fresh_snapshot(self):
        bridge, lease = paired()
        controls = Mock()
        controls.tab_bridge = bridge
        controls.desktop.transport = lease.transport
        controls.desktop._grant.return_value.window = {"hwnd": 22}
        controls.observer.foreground_window.return_value = {
            "hwnd": 33, "owner_hwnd": 22, "class_name": "#32770", "process": "chrome.exe",
        }
        waiting = Controls.real_tab_action(controls, "click", lease.token, "transport", "old", "e1")
        self.assertEqual(waiting["state"], "waiting_for_user")
        controls.fixture_tab_action.assert_not_called()
        controls.observer.foreground_window.return_value = {"hwnd": 22}
        self.assertEqual(Controls.real_tab_action(controls, "snapshot", lease.token, "transport")["state"],
                         "waiting_for_user")
        controls.fixture_tab_action.return_value = {"snapshot_id": "fresh"}
        self.assertEqual(Controls.real_tab_action(controls, "snapshot", lease.token, "transport", resume=True),
                         {"snapshot_id": "fresh"})
        self.assertIsNone(bridge.waiting_token)


class RoutesAndRecovery(TestCase):
    def test_routing_is_exact_and_frozen(self):
        routes = {"example.com": "research", "other.example": "real_tab"}
        policy = BrowserRoutes(routes, list(routes))
        routes["example.com"] = "changed"
        self.assertEqual(policy.get("https://example.com/doc"), "research")
        self.assertEqual(policy.get("https://other.example/doc"), "real_tab")
        for url in ("https://sub.example.com/doc", "https://example.com:444/", "http://example.com/",
                    "https://foo@example.com/"):
            self.assertIsNone(policy.get(url))
        with self.assertRaises(ValueError):
            BrowserRoutes({"example.com": "research"}, ["other.example"])
        with self.assertRaises(ValueError):
            RealTabBridge(["http://example.com"], Path("unused"))

    def test_structured_http_and_human_recovery(self):
        access = recovery("browser_http_403")
        self.assertEqual(access["http_status"], 403)
        self.assertNotIn("escalation_recommended", access)
        self.assertNotIn("escalation_recommended", recovery("browser_human_verification_required"))
        for code in ("browser_interactive_sign_in_required", "browser_client_certificate_required", "browser_real_tab_route"):
            result = recovery(code)
            self.assertEqual(result["escalation_recommended"], "real_chrome_tab")
            self.assertFalse(result["retryable"])

    def test_navigate_classifies_headers_without_echoing_their_contents(self):
        browser = Mock()
        browser._location.return_value = {"url": ORIGIN + "/"}
        for status, headers, code in (
            (403, {}, "browser_http_403"),
            (403, {"cf-mitigated": "challenge"}, "browser_human_verification_required"),
            (401, {"www-authenticate": "secret realm"}, "browser_interactive_sign_in_required"),
        ):
            with self.subTest(code=code):
                browser._page.goto.return_value = Mock(status=status, headers=headers)
                with self.assertRaises(BrowserError) as result:
                    IsolatedBrowser.navigate(browser, ORIGIN)
                self.assertEqual(result.exception.code, code)
                self.assertNotIn("secret realm", str(result.exception))
