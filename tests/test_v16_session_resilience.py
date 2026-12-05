"""Unit tests for the v1.6.1 session-resilience and approval-downgrade upgrades.

Covers: the independent idle-session lease-cleanup bridge (which must work whether
or not trace_mcp_transport is enabled), a format sentinel against a silent MCP SDK
upgrade breaking that bridge, Controls.stop() now releasing desktop grants in
ordinary (non-full-access) mode too, and the recovery.py retryable defaults added
earlier this session. Nothing here starts the private MCP listener or touches
production; LocalState/Controls instances all use a TemporaryDirectory.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import inspect
import logging
import threading
import time
import unittest
from unittest.mock import Mock

from gemini_computer_use.core import Controls
from gemini_computer_use.desktop_auth import AuthorizationPolicy, TaskGrant, WindowGrant
from gemini_computer_use.recovery import recovery_text
from gemini_computer_use.state import LocalState
from gemini_computer_use.server import create_app
from gemini_computer_use.transport_trace import _IDLE_MESSAGE, IdleSessionWatcher


def _record(message: str) -> logging.LogRecord:
    return logging.LogRecord("mcp.server.streamable_http_manager", logging.INFO, __file__, 0, message, None, None)


class IdleSessionWatcherTests(unittest.TestCase):
    def test_fires_the_callback_with_the_raw_session_id_on_a_matching_message(self):
        seen = []
        watcher = IdleSessionWatcher(seen.append)
        session_id = "3f9a1b2c4d5e6f708192a3b4c5d6e7f8"
        kept = watcher.filter(_record(f"Session {session_id} idle timeout"))
        self.assertTrue(kept, "the filter must never drop the record")
        self.assertEqual(seen, [session_id])

    def test_does_not_fire_for_an_unrelated_message(self):
        seen = []
        watcher = IdleSessionWatcher(seen.append)
        watcher.filter(_record("Created new transport with session ID: 3f9a1b2c4d5e6f708192a3b4c5d6e7f8"))
        watcher.filter(_record("Terminating session: 3f9a1b2c4d5e6f708192a3b4c5d6e7f8"))
        self.assertEqual(seen, [])

    def test_a_callback_exception_is_swallowed_and_the_record_still_passes(self):
        def explode(_session_id):
            raise RuntimeError("boom")

        watcher = IdleSessionWatcher(explode)
        kept = watcher.filter(_record("Session 3f9a1b2c4d5e6f708192a3b4c5d6e7f8 idle timeout"))
        self.assertTrue(kept)

    def test_session_logging_attaches_and_detaches_from_both_sdk_loggers(self):
        watcher = IdleSessionWatcher(lambda _sid: None)
        loggers = [logging.getLogger("mcp.server.streamable_http_manager"),
                   logging.getLogger("mcp.server.streamable_http")]
        for logger in loggers:
            self.assertNotIn(watcher, logger.filters)
        with watcher.session_logging():
            for logger in loggers:
                self.assertIn(watcher, logger.filters)
        for logger in loggers:
            self.assertNotIn(watcher, logger.filters)


class SdkIdleTimeoutFormatSentinelTests(unittest.TestCase):
    """Guards against a future mcp package upgrade silently breaking the bridge.

    If the SDK ever changes its idle-timeout log wording or the session id's shape,
    this test fails loudly here instead of the cleanup silently stopping to fire.
    """

    def test_installed_sdk_still_emits_the_expected_idle_timeout_log_template(self):
        from mcp.server import streamable_http_manager

        source = inspect.getsource(streamable_http_manager)
        self.assertIn("idle timeout", source,
                      "the installed mcp package no longer contains the literal "
                      "'idle timeout' wording our regex depends on")
        self.assertIn("{session_id} idle timeout", source,
                      "the installed mcp package no longer builds its idle-timeout "
                      "message as 'Session {session_id} idle timeout'")

    def test_our_regex_still_matches_a_message_built_the_same_way_the_sdk_builds_it(self):
        session_id = "3f9a1b2c4d5e6f708192a3b4c5d6e7f8"  # uuid4().hex shape: 32 lowercase hex chars.
        message = f"Session {session_id} idle timeout"
        match = _IDLE_MESSAGE.fullmatch(message)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), session_id)


class ActiveTransportCleanupTests(unittest.TestCase):
    CLOSED = "3f9a1b2c4d5e6f708192a3b4c5d6e7f8"
    LIVE = "6e7f83f9a1b2c4d5e6f708192a3b4c5d"

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = LocalState(Path(temporary.name))
        state.initialize()
        state.config["trace_mcp_transport"] = False
        self.controls = Controls(state)
        self.addCleanup(self.controls.shutdown)
        self.controls.browser = Mock()
        self.grants = self.controls.desktop.authorizations
        for token, transport in (("expired", self.CLOSED), ("live", self.LIVE)):
            until = time.monotonic() + 120
            self.grants.task_grants[token] = TaskGrant(token, transport, until, frozenset())
            self.grants.grants[token] = WindowGrant(token, token, transport, {}, until)
        self.app = create_app(state, self.controls, port=49160)

    def expire_transport(self):
        self.assertIsNone(self.app.trace)
        self.app.idle_watcher.filter(_record(f"Session {self.CLOSED} idle timeout"))

    def test_idle_event_actively_revokes_matching_grants_and_closes_the_browser(self):
        started = threading.Event()
        finish = threading.Event()

        def starting_browser():
            started.set()
            if not finish.wait(3):
                raise TimeoutError("The idle event was not tested during browser startup.")
            self.controls.browser_grant = "browser-token"
            self.controls.browser_session = "expired"
            self.controls.browser_transport = self.CLOSED

        future = self.controls.worker.submit(starting_browser)
        try:
            self.assertTrue(started.wait(3))
            self.expire_transport()
            self.assertEqual(set(self.grants.task_grants), {"live"})
            self.assertEqual(set(self.grants.grants), {"live"})
        finally:
            finish.set()
        future.result(3)
        self.controls.worker.submit(lambda: None).result(3)
        self.controls.browser.close.assert_called_once_with()
        self.assertIsNone(self.controls.browser_grant)
        self.assertIsNone(self.controls.browser_session)
        self.assertIsNone(self.controls.browser_transport)

    def test_idle_event_for_unrelated_transport_keeps_live_browser(self):
        self.controls.browser_grant = "live-browser"
        self.controls.browser_session = "live"
        self.controls.browser_transport = self.LIVE
        self.expire_transport()
        self.controls.worker.submit(lambda: None).result(3)
        self.controls.browser.close.assert_not_called()
        self.assertEqual(self.controls.browser_grant, "live-browser")


class ControlsStopReleasesOrdinaryGrantsTests(unittest.TestCase):
    def test_stop_clears_task_and_window_grants_even_without_full_access(self):
        with TemporaryDirectory() as temporary:
            controls = Controls(LocalState(Path(temporary)))
            try:
                self.assertIsNone(controls.full_access)
                grants = controls.desktop.authorizations
                policy = AuthorizationPolicy()
                task = TaskGrant("task-token", "some-transport", time.monotonic() + 120, policy.bundled_actions)
                grants.task_grants["task-token"] = task
                grants.grants["window-token"] = WindowGrant(
                    "window-token", "task-token", "some-transport",
                    {"hwnd": 1, "pid": 1, "process_started": 1, "thread_id": 1,
                     "class_name": "X", "process": "x.exe", "title": "t", "rect": [0, 0, 1, 1], "dpi": 96},
                    time.monotonic() + 120,
                )
                self.assertEqual(len(grants.task_grants), 1)
                self.assertEqual(len(grants.grants), 1)
                controls.stop()
                self.assertEqual(len(grants.task_grants), 0)
                self.assertEqual(len(grants.grants), 0)
            finally:
                controls.shutdown()


class RecoveryRetryableDefaultsTests(unittest.TestCase):
    def test_outcome_unknown_codes_default_to_not_retryable(self):
        text = recovery_text("action_outcome_unknown", "x", tool="click", outcome_unknown=True)
        self.assertIn('"retryable":false', text)

    def test_not_executed_codes_default_to_retryable(self):
        text = recovery_text("window_changed", "x", tool="click")
        self.assertIn('"retryable":true', text)

    def test_approval_unavailable_is_not_retryable_despite_being_not_executed(self):
        text = recovery_text("approval_unavailable", "x", tool="click")
        self.assertIn('"retryable":false', text)
        self.assertIn('"code":"approval_unavailable"', text)  # Compatibility: code text unchanged.

    def test_lease_expired_stays_explicitly_retryable(self):
        text = recovery_text("LEASE_EXPIRED", "x", tool="observe_window")
        self.assertIn('"retryable":true', text)

    def test_no_visual_change_is_structured_and_not_retryable(self):
        text = recovery_text("no_visual_change", "x", tool="click", outcome_unknown=True)
        self.assertIn('"code":"no_visual_change"', text)
        self.assertIn('"retryable":false', text)
        self.assertIn("observe_window", text)


if __name__ == "__main__":
    unittest.main()
