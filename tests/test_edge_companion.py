"""Edge companion contract, registration and foreground geometry."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import winreg

from gemini_computer_use.tab_leases import BrowserIdentity, TabError, TabLeases, physical_point
from gemini_computer_use.windows import WindowsObservationError, WindowsObserver, companion_process_identity


ROOT = Path(__file__).resolve().parents[1]
EDGE_PATH = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
ORIGIN = "https://example.com"


class EdgeCompanionTests(unittest.TestCase):
    def test_edge_image_requires_absolute_path_and_unelevated_process(self):
        with (patch("gemini_computer_use.windows._read_process", return_value=(EDGE_PATH, 123)),
              patch("gemini_computer_use.windows.ordinary_user_process", return_value=True) as ordinary):
            edge = companion_process_identity(44)
            self.assertEqual((edge.family, edge.pid, edge.started), ("edge", 44, 123))
            self.assertEqual(edge.image, EDGE_PATH.lower())
            ordinary.return_value = False
            self.assertIsNone(companion_process_identity(44))
        with patch("gemini_computer_use.windows._read_process", return_value=("msedge.exe", 123)):
            self.assertIsNone(companion_process_identity(44))

    def test_chrome_and_edge_cannot_claim_or_resume_each_others_lease(self):
        edge = BrowserIdentity("edge", EDGE_PATH, 44, 123)
        chrome = BrowserIdentity("chrome", CHROME_PATH, 48, 124)
        for expected, wrong in ((edge, chrome), (chrome, edge)):
            with self.subTest(browser=expected.family):
                leases = TabLeases(lambda: 10)
                key = leases.offer("task", "owner", "window", ORIGIN, 100, browser=expected)
                for browser in (wrong, None, BrowserIdentity(expected.family, expected.image, 77, 127)):
                    with self.assertRaisesRegex(TabError, "tab_pairing_denied"):
                        leases.claim(key, "connection", 17, ORIGIN, "document", browser=browser)
                lease = leases.claim(key, "connection", 17, ORIGIN, "document", browser=expected)
                leases.disconnect("connection")
                with self.assertRaisesRegex(TabError, "tab_lease_revoked"):
                    leases.resume(lease.token, "new", 17, ORIGIN, "document", browser=wrong)
                self.assertEqual(leases.resume(lease.token, "new", 17, ORIGIN, "document",
                                               browser=expected).browser, expected)

    def test_edge_viewport_rejects_second_visible_document_and_mismatched_geometry(self):
        observer = Mock()
        main = {"control_type": "Document", "name": "Fixture", "rect": [10, 120, 1010, 870]}
        sidebar = {"control_type": "Document", "name": "Sidebar", "rect": [1010, 120, 1300, 870]}
        observer.inspect_ui.return_value = {"elements": [main, sidebar]}
        with self.assertRaises(WindowsObservationError) as error:
            WindowsObserver.fixture_viewport(observer, 22, "Fixture")
        self.assertEqual(error.exception.code, "viewport_unverified")
        observer.inspect_ui.return_value = {"elements": [main, {**sidebar, "offscreen": True}]}
        rect = WindowsObserver.fixture_viewport(observer, 22, "Fixture")
        self.assertEqual(physical_point(rect, (800, 600, 1.25, 1, 0, 0), (40, 24)), (60, 150))
        with self.assertRaisesRegex(TabError, "viewport_unverified"):
            physical_point(rect, (700, 600, 1.25, 1, 0, 0), (40, 24))

    def test_edge_registration_is_idempotent_and_scoped(self):
        suffix = r"\NativeMessagingHosts\com.gemini_mcp.tab_fixture"
        roots = {"edge": r"Software\Microsoft\Edge", "chrome": r"Software\Google\Chrome"}

        def registrations(browser):
            result = {}
            for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, roots[browser] + suffix, 0,
                                        winreg.KEY_READ | view) as key:
                        result[view] = winreg.QueryValueEx(key, "")[0]
                except FileNotFoundError:
                    pass
            return result

        if registrations("edge"):
            self.skipTest("Preserve the existing Edge Native Messaging registration")
        chrome_before = registrations("chrome")
        with TemporaryDirectory(prefix="gemini-edge-registry-") as folder:
            folder = Path(folder)
            (folder / "instance.json").write_text("{}", encoding="utf-8")

            def run(action, directory=folder):
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-File",
                     str(ROOT / "native_host" / f"{action}-TabFixtureHost.ps1"),
                     "-Directory", str(directory), "-Browser", "edge"],
                    check=True, capture_output=True, timeout=20,
                )

            try:
                run("Install")
                before = registrations("edge")
                self.assertTrue(before)
                self.assertEqual(set(before.values()), {str(folder / "host.json")})
                run("Install")
                self.assertEqual(registrations("edge"), before)
                manifest = json.loads((folder / "host.json").read_bytes())
                self.assertEqual(manifest["allowed_origins"],
                                 ["chrome-extension://mlpbfolfbhdcgikodafakfpgbcghgmgf/"])
                run("Uninstall", folder / "foreign")
                self.assertEqual(registrations("edge"), before)
            finally:
                run("Uninstall")
                run("Uninstall")
            self.assertFalse(registrations("edge"))
            self.assertEqual(registrations("chrome"), chrome_before)
