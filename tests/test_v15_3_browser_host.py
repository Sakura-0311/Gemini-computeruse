"""The disposable browser host: protocol, deadlines, crash recovery and the switch."""

from __future__ import annotations

import io
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from gemini_computer_use.browser import BrowserError, IsolatedBrowser
from gemini_computer_use.browser_host import _decode, _encode, _StubBrowser, serve
from gemini_computer_use import browser_host_client
from gemini_computer_use.browser_host_client import HostedBrowser, _child_environment, select_browser


def call(source, sink, *requests, browser=None):
    """Feed request lines through serve() and return the decoded replies."""
    for request in requests:
        source.write(json.dumps(request) + "\n")
    source.seek(0)
    serve(browser or _StubBrowser(["example.com"]), source, sink)
    sink.seek(0)
    return [json.loads(line) for line in sink.read().splitlines() if line.strip()]


class Protocol(unittest.TestCase):
    def test_a_call_returns_the_value_and_keeps_the_id(self):
        browser = _StubBrowser(["example.com"])
        browser.start()
        replies = call(io.StringIO(), io.StringIO(),
                       {"id": 4, "method": "navigate", "args": {"url": "https://example.com/"}}, browser=browser)
        self.assertEqual(replies[-1]["id"], 4)
        self.assertTrue(replies[-1]["ok"])
        self.assertEqual(replies[-1]["value"]["url"], "https://example.com/")

    def test_binary_payloads_survive_the_round_trip(self):
        encoded = _encode(b"\x00\xffpayload")
        self.assertEqual(_decode(encoded), b"\x00\xffpayload")
        replies = call(io.StringIO(), io.StringIO(), {"id": 1, "method": "blob"})
        self.assertEqual(_decode(replies[-1]["value"]), b"\x00stub\xff")

    def test_a_browser_error_keeps_its_code(self):
        replies = call(io.StringIO(), io.StringIO(),
                       {"id": 2, "method": "navigate", "args": {"url": "https://example.com/"}})
        # The stub is not started, so navigate reports its own typed failure.
        self.assertFalse(replies[-1]["ok"])
        self.assertEqual(replies[-1]["error"]["code"], "browser_not_running")

    def test_an_unknown_operation_is_refused(self):
        replies = call(io.StringIO(), io.StringIO(), {"id": 3, "method": "__init__"})
        self.assertFalse(replies[-1]["ok"])
        self.assertEqual(replies[-1]["error"]["code"], "browser_host_protocol")

    def test_malformed_input_does_not_stop_the_host(self):
        source = io.StringIO("not json\n" + json.dumps({"id": 9, "method": "status"}) + "\n")
        sink = io.StringIO()
        serve(_StubBrowser(), source, sink)
        sink.seek(0)
        replies = [json.loads(line) for line in sink.read().splitlines()]
        self.assertFalse(replies[0]["ok"])
        self.assertTrue(replies[1]["ok"])

    def test_a_reply_survives_a_stream_that_cannot_encode_it(self):
        raw = io.BytesIO()
        sink = io.TextIOWrapper(raw, encoding="gbk", newline="")
        browser = _StubBrowser()
        browser.start()
        browser.echo = lambda value=None: {"text": "عربي"}
        serve(browser, io.StringIO(json.dumps({"id": 1, "method": "echo", "args": {"value": 1}}, ensure_ascii=False) + "\n"), sink)
        sink.flush()
        replies = [json.loads(line) for line in raw.getvalue().decode("ascii").splitlines() if line.strip()]
        self.assertTrue(replies[-1]["ok"])

    def test_shutdown_closes_the_browser_and_ends_the_loop(self):
        browser = _StubBrowser()
        browser.start()
        replies = call(io.StringIO(), io.StringIO(), {"id": 5, "method": "shutdown"}, browser=browser)
        self.assertTrue(replies[-1]["ok"])
        self.assertFalse(browser.running)

    def test_approved_target_binding_stays_in_child_and_cannot_be_reused_after_release(self):
        browser = _StubBrowser(["example.com"])
        target = object()
        used = []
        browser.bind_ref = lambda **_: target
        browser.click_ref = lambda binding: used.append(binding)
        browser.release_target = lambda binding: used.append(binding)
        with patch("gemini_computer_use.browser_host.secrets.token_urlsafe", return_value="opaque"):
            replies = call(io.StringIO(), io.StringIO(),
                           {"id": 1, "method": "bind_ref"},
                           {"id": 2, "method": "click_ref", "args": {"binding": "opaque"}},
                           {"id": 3, "method": "release_target", "args": {"binding": "opaque"}},
                           {"id": 4, "method": "click_ref", "args": {"binding": "opaque"}}, browser=browser)
        self.assertEqual(replies[0]["value"], "opaque")
        self.assertTrue(replies[1]["ok"] and replies[2]["ok"])
        self.assertEqual(replies[3]["error"]["code"], "browser_target_changed")
        self.assertEqual(used, [target, target])


class RealChild(unittest.TestCase):
    """These tests spawn the actual module; no Playwright is involved thanks to --stub."""

    def browser(self, **options):
        return HostedBrowser(["example.com"], stub=True, headless=True, **options)

    def test_start_navigate_and_close_run_in_a_child_process(self):
        browser = self.browser()
        try:
            self.assertEqual(browser.start(), {"state": "ready"})
            self.assertTrue(browser.running)
            self.assertEqual(browser.navigate("https://example.com/")["url"], "https://example.com/")
            self.assertEqual(browser.blob(), b"\x00stub\xff")
            self.assertNotEqual(browser._process.pid, 0)
        finally:
            browser.close()
        self.assertFalse(browser.running)

    def test_close_is_safe_when_nothing_ran(self):
        self.assertEqual(self.browser().close(), {"state": "closed"})

    def test_an_exception_inside_the_child_keeps_the_child_alive(self):
        browser = self.browser()
        try:
            browser.start()
            with self.assertRaises(BrowserError) as caught:
                browser.explode()
            self.assertEqual(caught.exception.code, "browser_failed")
            self.assertTrue(browser.running)
        finally:
            browser.close()

    def test_a_dead_child_reports_a_lost_host(self):
        browser = self.browser()
        try:
            browser.start()
            with self.assertRaises(BrowserError) as caught:
                browser.halt()
            self.assertEqual(caught.exception.code, "browser_host_lost")
            self.assertFalse(browser.running)
        finally:
            browser.close()

    def test_a_call_that_overruns_its_deadline_is_killed(self):
        browser = self.browser()
        try:
            browser.start()
            with self.assertRaises(BrowserError) as caught:
                browser.slow(seconds=5, timeout=0.6)
            self.assertEqual(caught.exception.code, "browser_host_timeout")
            self.assertIsNone(browser._process)
        finally:
            browser.close()

    def test_a_dead_child_stops_reporting_running(self):
        """A crashed host must not keep the session wedged as "already active"."""
        browser = HostedBrowser(["example.com"], stub=True, headless=True)
        browser.start()
        self.assertTrue(browser.running)
        browser._process.kill()
        browser._process.wait(timeout=10)
        self.assertFalse(browser.running)
        # and the next session must be allowed to start again
        browser.start()
        self.assertTrue(browser.running)
        browser.close()

    def test_the_handshake_deadline_is_bounded(self):
        browser = HostedBrowser(["example.com"], stub=True, stall=5.0)
        with patch.object(browser_host_client, "READY_TIMEOUT_SECONDS", 0.6):
            with self.assertRaises(BrowserError) as caught:
                browser.start()
        self.assertEqual(caught.exception.code, "browser_host_timeout")
        self.assertIsNone(browser._process)
        browser.close()

    def test_a_check_callback_aborts_the_wait(self):
        browser = self.browser()
        try:
            browser.start()

            def revoked():
                raise BrowserError("The grant expired.", code="approval_unavailable")

            with self.assertRaises(BrowserError) as caught:
                browser.slow(seconds=5, check=revoked)
            self.assertEqual(caught.exception.code, "approval_unavailable")
        finally:
            browser.close()


class RestartBudget(unittest.TestCase):
    def test_the_host_stops_respawning_after_the_budget(self):
        browser = HostedBrowser(["example.com"], stub=True)
        now = time.monotonic()
        browser._crashes = [now, now, now]
        with self.assertRaises(BrowserError) as caught:
            browser.start()
        self.assertEqual(caught.exception.code, "driver_unavailable")
        self.assertIn("restart", str(caught.exception).casefold())

    def test_old_crashes_do_not_count(self):
        browser = HostedBrowser(["example.com"], stub=True)
        stale = time.monotonic() - browser_host_client.RESTART_WINDOW_SECONDS - 5
        browser._crashes = [stale, stale, stale]
        try:
            self.assertEqual(browser.start(), {"state": "ready"})
        finally:
            browser.close()


class Switching(unittest.TestCase):
    def test_the_default_mode_is_the_child_process(self):
        self.assertIsInstance(select_browser({}, ["example.com"]), HostedBrowser)

    def test_the_inline_mode_is_still_available(self):
        self.assertIsInstance(select_browser({"browser_host_mode": "inline"}, ["example.com"]), IsolatedBrowser)

    def test_an_unknown_mode_is_refused(self):
        with self.assertRaises(ValueError):
            select_browser({"browser_host_mode": "maybe"}, ["example.com"])

    def test_the_child_environment_carries_no_credential(self):
        environment = _child_environment()
        self.assertIn("PYTHONPATH", environment)
        self.assertEqual(environment["PYTHONUTF8"], "1")
        for name in environment:
            lowered = name.casefold()
            for word in ("lease", "token", "secret", "password", "credential"):
                self.assertNotIn(word, lowered, name)

    def test_positional_arguments_use_the_inline_signature(self):
        browser = HostedBrowser(["example.com"], stub=True)
        try:
            browser.start()
            self.assertEqual(browser.navigate("https://example.com/")["url"], "https://example.com/")
        finally:
            browser.close()


if __name__ == "__main__":
    unittest.main()
