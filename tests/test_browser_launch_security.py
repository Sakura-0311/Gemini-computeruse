import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from gemini_computer_use.browser import (
    BrowserError, IsolatedBrowser, _public_connection, validate_public_browser_host,
)
from gemini_computer_use.core import Controls
from gemini_computer_use.desktop import ActionRejected, Desktop, chrome_destination
from gemini_computer_use.state import LocalState
from gemini_computer_use.windows import _editable
from gemini_computer_use.worker_job import WorkerJob


class FrontendUrlTests(unittest.TestCase):
    def test_plain_https_name_is_accepted(self):
        self.assertEqual(chrome_destination("https://www.example.com"),
                         ("https://www.example.com/", True))

    def test_non_https_and_non_public_address_forms_are_rejected(self):
        for url in (
            "http://www.example.com", "https://localhost", "https://box.local",
            "https://box.lan", "https://box.internal", "https://home.arpa",
            "https://box.home.arpa", "https://127.0.0.1", "https://10.0.0.1",
            "https://172.16.0.1", "https://192.168.0.1", "https://169.254.1.1",
            "https://198.18.0.1", "https://[::1]", "https://1.1.1.1",
        ):
            with self.subTest(url=url), self.assertRaises(ActionRejected):
                chrome_destination(url)


class ForegroundNavigationTests(unittest.TestCase):
    """The visible Chrome tool validates addresses syntactically; DNS stays local to the isolated browser."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.desktop = Desktop(Mock(), Event(), Event(), Path(temporary.name) / "desktop-authorization.json")

    @staticmethod
    def _chrome():
        return {
            "hwnd": 42, "pid": 7, "process_started": 10, "thread_id": 11,
            "class_name": "Chrome_WidgetWin_1", "process": "chrome.exe", "title": "YouTube",
            "rect": [0, 0, 64, 64],
        }

    @staticmethod
    def _address():
        return {
            "pid": 7, "runtime_id": [99], "name": "Address and search bar",
            "automation_id": "view_1012", "control_type": "Edit", "password": False,
        }

    def test_navigation_delivers_a_public_name_without_a_dns_lookup(self):
        desktop = self.desktop
        desktop.observer.chrome_address_bar_available.return_value = True
        desktop.observer.focused_element.return_value = self._address()
        with (
            patch.object(desktop, "current", return_value=self._chrome()),
            patch.object(desktop, "_approve_window_action") as approve,
            patch.object(desktop, "_same_target", side_effect=lambda _lease, _window: self._chrome()),
            patch.object(desktop, "_wait_for_address", side_effect=[
                (self._address(), ""), (self._address(), "https://www.youtube.com/"),
            ]),
            patch("gemini_computer_use.desktop.send_input") as send,
            patch("gemini_computer_use.browser.socket.getaddrinfo",
                  side_effect=AssertionError("Desktop navigation must not resolve DNS locally")),
        ):
            result = desktop.navigate_browser("lease", "https://www.youtube.com/")
        self.assertTrue(result["delivered"])
        self.assertEqual(result["url"], "https://www.youtube.com/")
        approve.assert_called_once()
        self.assertEqual(send.call_count, 3)

    def test_local_names_and_ip_literals_are_rejected_before_approval_or_dns(self):
        desktop = self.desktop
        desktop.observer.chrome_address_bar_available.return_value = True
        with (
            patch.object(desktop, "current", return_value=self._chrome()),
            patch.object(desktop, "_approve_window_action") as approve,
            patch("gemini_computer_use.browser.socket.getaddrinfo",
                  side_effect=AssertionError("Desktop navigation must not resolve DNS locally")),
        ):
            for url in ("http://www.youtube.com", "https://localhost", "https://box.local",
                        "https://box.lan", "https://box.internal", "https://box.home.arpa",
                        "https://127.0.0.1", "https://10.0.0.1", "https://1.1.1.1"):
                with self.subTest(url=url), self.assertRaises(ActionRejected):
                    desktop.navigate_browser("lease", url)
        approve.assert_not_called()


class PublicDnsTests(unittest.TestCase):
    def test_only_public_addresses_are_accepted(self):
        def address(value):
            family = socket.AF_INET6 if ":" in value else socket.AF_INET
            return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (value, 443)

        def lookup(*values):
            return patch("gemini_computer_use.browser.socket.getaddrinfo", return_value=[address(value) for value in values])

        with lookup("1.1.1.1", "2606:4700:4700::1111"):
            validate_public_browser_host("www.example.com")
        for blocked in ("127.0.0.1", "10.1.1.1", "169.254.1.1", "192.168.1.1",
                        "::1", "::ffff:127.0.0.1", "fc00::10", "198.18.0.146", "224.0.0.1"):
            with self.subTest(blocked=blocked), lookup("1.1.1.1", blocked), self.assertRaises(BrowserError):
                validate_public_browser_host("www.example.com")

    def test_local_hostname_ip_literal_and_lookup_failure_are_rejected(self):
        with patch("gemini_computer_use.browser.socket.getaddrinfo", side_effect=OSError) as dns:
            for host in ("localhost", "printer.lan", "host.local", "host.internal",
                         "host.home.arpa.", "127.0.0.1", "::1"):
                with self.subTest(host=host), self.assertRaises(BrowserError):
                    validate_public_browser_host(host)
            dns.assert_not_called()
            with self.assertRaises(BrowserError):
                validate_public_browser_host("www.example.com")
            dns.assert_called_once()


    def test_fake_ip_is_diagnosed_without_permitting_navigation(self):
        for values in [("198.18.0.146",), ("1.1.1.1", "198.19.255.254"), ("::ffff:198.18.0.146",)]:
            records = [(socket.AF_INET6 if ":" in ip else socket.AF_INET,
                        socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443)) for ip in values]
            with (self.subTest(values=values),
                  patch("gemini_computer_use.browser.socket.getaddrinfo", return_value=records),
                  self.assertRaises(BrowserError) as caught):
                validate_public_browser_host("www.example.com")
            self.assertEqual(caught.exception.code, "browser_proxy_fake_ip")
            self.assertIn("real public DNS", str(caught.exception))

    def test_fake_ip_does_not_mask_a_private_answer(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))
                   for ip in ("198.18.0.146", "169.254.169.254")]
        with (patch("gemini_computer_use.browser.socket.getaddrinfo", return_value=records),
              self.assertRaises(BrowserError) as caught):
            validate_public_browser_host("www.example.com")
        self.assertIsNone(caught.exception.code)

    def test_broker_never_connects_to_fake_ip_or_falls_back_to_system_proxy(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("198.18.0.146", 443))]
        with (patch("gemini_computer_use.browser.socket.getaddrinfo", return_value=records),
              patch("gemini_computer_use.browser.socket.socket") as connect_direct,
              patch("gemini_computer_use.browser.socket.create_connection") as connect_proxy,
              self.assertRaisesRegex(OSError, "Fake-IP")):
            _public_connection("www.example.com")
        connect_direct.assert_not_called()
        connect_proxy.assert_not_called()


class BrowserVisibilityTests(unittest.TestCase):
    def test_visible_override_is_opt_in_and_returned_for_the_launched_session(self):
        with TemporaryDirectory() as folder:
            state = LocalState(Path(folder))
            state.config.update(browser_allowed_hosts=["example.com"], browser_headless=True)
            controls = Controls(state)
            try:
                with (
                    patch.object(controls.browser, "start", return_value={"state": "ready"}) as start,
                    patch.object(controls.desktop, "authorize_mcp_action", return_value="test-task") as approve,
                ):
                    with self.assertRaises(ActionRejected):
                        controls.start_browser(visible=True)
                    start.assert_not_called()
                    approve.assert_not_called()
                    baseline = controls.start_browser()
                    self.assertFalse(baseline["visible"])
                    state.config["allow_browser_visibility_override"] = True
                    visible = controls.start_browser(visible=True)
                    self.assertTrue(visible["visible"])
                    self.assertIn("显示隔离窗口", approve.call_args.args[-1])
                    start.assert_called_with(None, headless=False)
            finally:
                controls.shutdown()

    def test_browser_mode_returns_to_local_default_after_close(self):
        engine = IsolatedBrowser(["example.com"], headless=True)
        driver = Mock()
        chromium = driver.start.return_value.chromium
        launched = chromium.launch.return_value
        context = launched.new_context.return_value
        page = context.new_page.return_value
        page.is_closed.return_value = False
        context.pages = [page]
        with (
            patch("playwright.sync_api.sync_playwright", return_value=driver),
            patch("gemini_computer_use.browser._ConnectProxy") as proxy,
        ):
            proxy.return_value.url = "http://127.0.0.1:38881"
            engine.start(headless=False)
            options = chromium.launch.call_args.kwargs
            self.assertFalse(options["headless"])
            self.assertTrue(options["chromium_sandbox"])
            self.assertEqual(options["proxy"], {"server": "http://127.0.0.1:38881", "bypass": "<-loopback>"})
            self.assertFalse(engine.headless)
            engine.close()
            self.assertTrue(engine.headless)
            engine.start()
            self.assertTrue(chromium.launch.call_args.kwargs["headless"])
            engine.close()


class BrowserAddressBarTests(unittest.TestCase):
    def test_discovery_can_check_editability_before_focus_but_input_still_requires_focus(self):
        data = {"password": False, "enabled": True, "offscreen": False, "focused": False, "control_type": "Edit"}
        pattern = Mock()
        pattern.QueryInterface.return_value.CurrentIsReadOnly = False
        element = SimpleNamespace(CurrentIsKeyboardFocusable=True, GetCurrentPropertyValue=lambda _key: True,
                                  GetCurrentPattern=lambda _key: pattern)
        self.assertFalse(_editable(element, data))
        self.assertTrue(_editable(element, data, require_focus=False))
        self.assertFalse(_editable(element, {**data, "password": True}, require_focus=False))
        self.assertFalse(_editable(element, {**data, "offscreen": True}, require_focus=False))


class WorkerJobWindowTests(unittest.TestCase):
    def test_process_membership_distinguishes_isolated_workers_from_normal_processes(self):
        job = WorkerJob()
        with subprocess.Popen([sys._base_executable, "-c", "import time; time.sleep(20)"],
                              creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                self.assertFalse(job.contains(os.getpid()))
                self.assertFalse(job.contains(child.pid))
                job.add_process(child.pid)
                self.assertTrue(job.contains(child.pid))
            finally:
                job.stop()
                if child.poll() is None:
                    child.kill()
