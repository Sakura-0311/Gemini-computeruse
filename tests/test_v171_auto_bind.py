"""Startup bridge credentials and silent foreground-tab binding."""

import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock

from gemini_computer_use.core import Controls
from gemini_computer_use.input_devices import ActionRejected
from gemini_computer_use.recovery import recovery_text
from gemini_computer_use.tab_bridge import INSTANCE_FILE, PrivateTabBridge, RealTabBridge, decode, write_instance_file
from gemini_computer_use.tab_leases import BrowserIdentity, TabError


ORIGIN = "http://127.0.0.1:54321"
TITLE = "Gemini Tab Fixture " + "b" * 24
EDGE = BrowserIdentity("edge", r"c:\program files (x86)\microsoft\edge\application\msedge.exe", 44, 123)


def edge_bridge():
    bridge = PrivateTabBridge(ORIGIN, TITLE, browser="edge")
    bridge.leases.revoke()
    return bridge


def mock_controls(bridge, *, scope_only=True, scopes=("browser",), foreground=22):
    controls = Mock()
    controls.tab_bridge = bridge
    controls.desktop.transport = "transport"
    controls.desktop.approval_settings = SimpleNamespace(
        mode="scope_only" if scope_only else "interactive",
        scope_only=scope_only, scopes=frozenset(scopes),
    )
    controls.desktop._grant.return_value = SimpleNamespace(
        window={"hwnd": 22}, desktop_session="task", background=False, expires_at=time.monotonic() + 60,
    )
    controls.desktop.authorizations.valid_session.return_value = SimpleNamespace(expires_at=time.monotonic() + 60)
    controls.observer.window_info.return_value = {"hwnd": 22, "process": "msedge.exe"}
    controls.observer.foreground_window.return_value = {"hwnd": foreground}
    controls.observer.companion_browser.return_value = EDGE
    return controls


def wait_for(predicate, timeout=2.0):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= end:
            raise AssertionError("The expected bridge state did not arrive.")
        time.sleep(.01)


class BridgeCredentialTests(unittest.TestCase):
    def test_descriptor_payload_and_current_user_only_acl(self):
        try:
            import win32api
            import win32con
            import win32security
        except ImportError:
            self.skipTest("Optional bridge credential requires pywin32")
        with TemporaryDirectory() as folder:
            path = write_instance_file(folder, {"pipe": r"\\.\pipe\GeminiTab-" + "c" * 32,
                                                "secret": "secret", "pid": 1, "epoch": "c" * 32})
            self.assertEqual(path.name, INSTANCE_FILE)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["epoch"], "c" * 32)
            descriptor = win32security.GetNamedSecurityInfo(
                str(path), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION,
            )
            dacl = descriptor.GetSecurityDescriptorDacl()
            self.assertEqual(dacl.GetAceCount(), 1)
            ace = dacl.GetAce(0)
            self.assertEqual(ace[1], 0x1F01FF)
            token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
            try:
                user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            finally:
                token.Close()
            self.assertEqual(ace[2], user)

            rotated = write_instance_file(folder, {"pipe": r"\\.\pipe\GeminiTab-" + "d" * 32,
                                                   "secret": "next", "pid": 1, "epoch": "d" * 32})
            self.assertEqual(json.loads(rotated.read_text(encoding="utf-8"))["epoch"], "d" * 32)

    def test_real_tab_listener_publishes_and_removes_the_descriptor(self):
        with TemporaryDirectory() as folder:
            bridge = RealTabBridge(["https://example.com"], Path(folder))
            descriptor = Path(folder) / INSTANCE_FILE
            with bridge.listen():
                payload = json.loads(descriptor.read_text(encoding="utf-8"))
                self.assertEqual(payload["pipe"], bridge.name)
                self.assertEqual(payload["secret"], bridge.secret)
                self.assertEqual(payload["epoch"], bridge.epoch)
                self.assertEqual(bridge.leases.lease, None)
            self.assertFalse(descriptor.exists())

    def test_decode_accepts_bind_reply_and_rejects_unknown_codes(self):
        body = json.dumps({"v": 1, "type": "bind_reply", "request": "r", "code": "tab_pairing_denied"}).encode()
        self.assertEqual(decode(body)["type"], "bind_reply")
        for bad in ({"v": 1, "type": "bind_reply", "request": "r"},
                    {"v": 1, "type": "bind_reply", "request": "r", "code": "x" * 300}):
            with self.assertRaisesRegex(TabError, "tab_protocol_error"):
                decode(json.dumps(bad).encode())


class SilentBindTests(unittest.TestCase):
    def test_bind_request_reaches_an_idle_extension_and_claims_the_lease(self):
        bridge = edge_bridge()
        result = {}

        def caller():
            result["lease"] = bridge.request_bind("task", "transport", "window", ORIGIN,
                                                  time.monotonic() + 30, "session", browser=EDGE)

        thread = threading.Thread(target=caller)
        thread.start()
        wait_for(lambda: bridge.bind_request is not None)
        request = bridge.message("conn", {"type": "poll"})
        self.assertEqual((request["op"], request["origin"]), ("bind", ORIGIN))
        claim = bridge.message("conn", {"type": "claim", "pairing": request["pairing"], "tab": 17,
                                        "origin": ORIGIN, "document": "doc"}, browser=EDGE)
        thread.join(2)
        self.assertEqual(result["lease"], claim["lease"])
        self.assertIsNone(bridge.bind_request)
        self.assertEqual(bridge.leases.current().tab, 17)

    def test_extension_failure_is_returned_as_the_bind_error(self):
        bridge = edge_bridge()
        result = {}

        def caller():
            try:
                bridge.request_bind("task", "transport", "window", ORIGIN, time.monotonic() + 30,
                                    "session", browser=EDGE)
            except TabError as error:
                result["error"] = error.code

        thread = threading.Thread(target=caller)
        thread.start()
        wait_for(lambda: bridge.bind_request is not None)
        request = bridge.message("conn", {"type": "poll"})
        bridge.message("conn", {"type": "bind_reply", "request": request["request"],
                                "code": "tab_pairing_denied"})
        thread.join(2)
        self.assertEqual(result["error"], "tab_pairing_denied")
        self.assertIsNone(bridge.leases.lease)

    def test_bind_timeout_revokes_the_offered_lease(self):
        bridge = edge_bridge()
        with self.assertRaisesRegex(TabError, "tab_bind_timeout"):
            bridge.request_bind("task", "transport", "window", ORIGIN, time.monotonic() + 30,
                                "session", browser=EDGE, timeout=.2)
        self.assertIsNone(bridge.leases.lease)
        self.assertIsNone(bridge.bind_request)
        self.assertIn('"next":"local_pairing"', recovery_text("tab_bind_timeout", "t", tool="browser_real_tab_bind"))


class ScopeGatedBindTests(unittest.TestCase):
    def bind(self, controls, bridge, origin=ORIGIN):
        result = {}

        def caller():
            try:
                result["value"] = Controls.bind_real_tab(controls, "task", "window", origin, "session")
            except (TabError, ActionRejected) as error:
                result["error"] = error

        thread = threading.Thread(target=caller)
        thread.start()
        return thread, result

    def test_scope_only_with_browser_scope_binds_without_a_pairing_code(self):
        bridge = edge_bridge()
        controls = mock_controls(bridge)
        thread, result = self.bind(controls, bridge)
        wait_for(lambda: bridge.bind_request is not None)
        request = bridge.message("conn", {"type": "poll"})
        bridge.message("conn", {"type": "claim", "pairing": request["pairing"], "tab": 17,
                                "origin": ORIGIN, "document": "doc"}, browser=EDGE)
        thread.join(2)
        self.assertEqual(result["value"]["state"], "bound")
        self.assertEqual(result["value"]["browser"], "edge")
        self.assertNotIn("pairing_code", result["value"])

    def test_scope_only_without_browser_scope_is_not_executed(self):
        bridge = edge_bridge()
        controls = mock_controls(bridge, scopes=("window_grants",))
        controls.desktop.require_scope.side_effect = ActionRejected(
            "Select 'browser' in the console.", code="scope_not_granted")
        thread, result = self.bind(controls, bridge)
        thread.join(1)
        self.assertEqual(result["error"].code, "scope_not_granted")
        hint = recovery_text("scope_not_granted", "x", tool="browser_real_tab_bind")
        self.assertIn('"outcome":"not_executed"', hint)
        self.assertIn('"retryable":false', hint)
        self.assertIsNone(bridge.bind_request)

    def test_interactive_mode_keeps_manual_pairing(self):
        bridge = edge_bridge()
        controls = mock_controls(bridge, scope_only=False)
        thread, result = self.bind(controls, bridge)
        thread.join(1)
        value = result["value"]
        self.assertEqual(value["state"], "waiting_for_user")
        self.assertEqual(len(value["pairing_code"]), 22)
        self.assertIsNone(bridge.bind_request)

    def test_background_window_or_other_foreground_is_rejected(self):
        bridge = edge_bridge()
        controls = mock_controls(bridge, foreground=99)
        thread, result = self.bind(controls, bridge)
        thread.join(1)
        self.assertEqual(result["error"].code, "foreground_changed")
        self.assertIsNone(bridge.leases.lease)
        controls = mock_controls(bridge)
        controls.desktop._grant.return_value.background = True
        thread, result = self.bind(controls, bridge)
        thread.join(1)
        self.assertEqual(result["error"].code, "tab_pairing_denied")

    def test_fixture_and_real_bridges_accept_edge_and_chrome(self):
        fixture = PrivateTabBridge(ORIGIN, TITLE, browser="edge")
        self.assertEqual(fixture.origins, frozenset((ORIGIN,)))
        self.assertTrue(fixture.accepts_browser(EDGE))
        self.assertFalse(fixture.accepts_browser(BrowserIdentity("chrome", "c:\\chrome.exe", 4, 5)))
        real = RealTabBridge(["https://example.com"], Path("unused"))
        self.assertTrue(real.accepts_browser(EDGE))
        self.assertTrue(real.accepts_browser(BrowserIdentity("chrome", "c:\\chrome.exe", 4, 5)))


if __name__ == "__main__":
    unittest.main()