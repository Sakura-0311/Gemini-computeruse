import struct
import threading
import time
import unittest
from unittest.mock import Mock

from gemini_computer_use.core import Controls
from gemini_computer_use.desktop import Desktop
from gemini_computer_use.tab_bridge import MAX_FRAME, PrivateTabBridge, decode, encode
from gemini_computer_use.tab_leases import TabError, TabLeases, physical_point


ORIGIN = "http://127.0.0.1:54321"
TITLE = "Gemini Tab Fixture " + "a" * 24


class TabProtocolTests(unittest.TestCase):
    def test_strict_envelope_and_limit(self):
        data = encode({"v": 1, "type": "poll"})
        self.assertEqual(struct.unpack("<I", data[:4])[0], len(data) - 4)
        self.assertEqual(decode(data[4:]), {"v": 1, "type": "poll"})
        for bad in (b'{"v":1,"type":"shell"}', b'{"v":1,"type":"poll","args":{}}',
                    b'{"v":1,"v":1,"type":"poll"}', b'{"v":true,"type":"poll"}', b'\xff'):
            with self.subTest(bad=bad), self.assertRaisesRegex(TabError, "tab_protocol_error"):
                decode(bad)
        with self.assertRaisesRegex(TabError, "tab_protocol_error"):
            encode({"text": "a" * MAX_FRAME})

    def test_production_and_nonfixture_origins_rejected(self):
        for origin in ("http://127.0.0.1:8001", "https://example.org", ORIGIN + "/"):
            with self.assertRaises(ValueError):
                PrivateTabBridge(origin, TITLE)

    def test_racing_revoke_unblocks_dom_read(self):
        bridge = PrivateTabBridge(ORIGIN, TITLE)
        key = bridge.leases.offer("task", "transport", "window", ORIGIN, time.monotonic() + 15)
        lease = bridge.leases.claim(key, "conn", 1, ORIGIN, "document")
        result = []

        def worker():
            try:
                bridge.snapshot(lease)
            except TabError as error:
                result.append(error.code)

        thread = threading.Thread(target=worker)
        thread.start()
        bridge.leases.revoke(transport="transport")
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, ["tab_lease_revoked"])


class TabLeaseTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=10)
        self.leases = TabLeases(self.clock)
        self.key = self.leases.offer("task", "transport", "window", ORIGIN, 120)

    def claim(self):
        return self.leases.claim(self.key, "conn", 3, ORIGIN, "document")

    def test_single_lease_and_one_time_origin_bound_pairing(self):
        with self.assertRaisesRegex(TabError, "tab_pairing_denied"):
            self.leases.claim(self.key, "conn", 3, ORIGIN + "0", "document")
        lease = self.claim()
        self.assertEqual(lease.kind, "real_tab")
        with self.assertRaisesRegex(TabError, "tab_pairing_denied"):
            self.claim()
        with self.assertRaisesRegex(TabError, "tab_lease_busy"):
            self.leases.offer("other", "transport", "window", ORIGIN, 120)

    def test_disconnect_suspends_and_resume_changes_generation(self):
        before = self.claim()
        self.leases.disconnect("conn")
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            self.leases.current()
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            self.leases.resume(before.token, "new", 3, ORIGIN, "another")
        after = self.leases.resume(before.token, "new", 3, ORIGIN, "document")
        self.assertGreater(after.generation, before.generation)
        self.leases.disconnect("conn")
        self.assertEqual(self.leases.current(), after)

    def test_heartbeat_cannot_extend_disconnect_grace(self):
        lease = self.claim()
        self.leases.disconnect("conn")
        self.clock.return_value = 15
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            self.leases.resume(lease.token, "new", 3, ORIGIN, "document")

    def test_idle_transport_keeps_unrelated_grants(self):
        self.claim()
        controls = Mock()
        controls.tab_bridge.leases = self.leases
        controls._shutting_down = False
        controls.browser = None
        controls._control_changed = threading.Condition()
        Controls.close_desktop_transport(controls, "unrelated")
        self.leases.current()
        Controls.close_desktop_transport(controls, "transport")
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            self.leases.current()

    def test_stop_blocks_claim_and_new_offer(self):
        self.claim()
        self.leases.revoke(stop=True)
        with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
            self.leases.current()
        with self.assertRaisesRegex(TabError, "emergency_stop"):
            self.leases.offer("task", "transport", "window", ORIGIN, 120)


class TabGeometryTests(unittest.TestCase):
    def test_negative_monitor_dpi_and_viewport_shift(self):
        viewport = (800, 600, 1.25, 1, 0, 0)
        point = (80, 40)
        self.assertEqual(physical_point((-1000, 100, 0, 850), viewport, point), (-900, 150))
        self.assertEqual(physical_point((-1000, 132, 0, 882), viewport, point), (-900, 182))

    def test_rejects_mismatch_visual_scaling_offsets_and_invalid_numbers(self):
        rect = (0, 10, 1000, 760)
        for viewport in ((800, 600, 1.25, 2, 0, 0), (800, 600, 1.25, 1, 0, 1),
                         (800, 600, 1, 1, 0, 0), (800, 600, float("nan"), 1, 0, 0), None):
            with self.assertRaisesRegex(TabError, "viewport_unverified"):
                physical_point(rect, viewport, (25, 50))

    def test_changed_native_window_rejects_at_commit(self):
        desktop = Mock()
        window = {"hwnd": 1, "process": "chrome.exe", "title": TITLE, "rect": [0, 0, 1000, 800]}
        desktop.current.return_value = window
        desktop.observer.fixture_viewport.return_value = (0, 40, 1000, 790)
        desktop.observer.elements_at_point.return_value = [{"control_type": "Document", "name": TITLE}]
        desktop.observer.foreground_window.return_value = {**window, "title": "Another tab"}
        delivered = Mock()

        def mouse(*args, commit):
            commit(delivered)

        desktop._mouse.side_effect = mouse
        with self.assertRaisesRegex(RuntimeError, "lost foreground"):
            Desktop.click_fixture_tab(desktop, "lease", TITLE, lambda _: ((80, 100), {}),
                                      Mock(), lambda perform: perform())
        delivered.assert_not_called()


class PipeSecurityTests(unittest.TestCase):
    def test_explicit_dacl_does_not_grant_generic_write_or_anonymous(self):
        try:
            import win32api
            from gemini_computer_use.tab_pipe import identity, security_attributes
        except ImportError:
            self.skipTest("Optional private pipe requires pywin32")
        try:
            user, _, logon = identity(win32api.GetCurrentProcess())
        except PermissionError:
            self.skipTest("Not running in an interactive Windows session")
        acl = security_attributes(user, logon).SECURITY_DESCRIPTOR.GetSecurityDescriptorDacl()
        self.assertEqual(acl.GetAceCount(), 2)
        self.assertEqual([acl.GetAce(index)[1] for index in range(2)], [0x12018b, 0x12018b])

    def test_live_pipe_requires_instance_secret_and_suspends_on_eof(self):
        try:
            import win32file
            from gemini_computer_use.tab_pipe import PipeServer
        except ImportError:
            self.skipTest("Optional private pipe requires pywin32")
        bridge = PrivateTabBridge(ORIGIN, TITLE)
        try:
            server = PipeServer(bridge)
        except PermissionError:
            self.skipTest("Not running in an interactive Windows session")
        pairing = bridge.leases.offer("task", "transport", "window", ORIGIN, time.monotonic() + 15)

        def connect():
            return win32file.CreateFile(bridge.name, 0x12018b, 0, None, 3, 0x110000, None)

        def exchange(client, **message):
            win32file.WriteFile(client, encode({"v": 1, **message}))
            _, header = win32file.ReadFile(client, 4)
            _, body = win32file.ReadFile(client, struct.unpack("<I", header)[0])
            import json
            return json.loads(body)

        with server:
            client = connect()
            try:
                self.assertTrue(exchange(client, type="hello", secret=bridge.secret)["ok"])
                result = exchange(client, type="claim", pairing=pairing, tab=1, origin=ORIGIN, document="doc")
                self.assertTrue(result["ok"])
                self.assertEqual(bridge.leases.current().token, result["lease"])
            finally:
                client.Close()
            deadline = time.monotonic() + 1
            while bridge.leases.lease.disconnected is None and time.monotonic() < deadline:
                time.sleep(.02)
            with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
                bridge.leases.current()
            client = connect()
            try:
                import pywintypes
                with self.assertRaises(pywintypes.error):
                    exchange(client, type="hello", secret="wrong")
            finally:
                client.Close()
