from threading import Event
from unittest import TestCase
from unittest.mock import patch

from gemini_computer_use.foreground_guard import InputTarget, Takeover, input_target
from gemini_computer_use.input_devices import (
    ActionRejected, _guarded_batches, _releases_for, drag_events, send_input, text_events,
)


class TestGuard:
    healthy = True

    def __init__(self):
        self.interrupted = Event()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None


class ForegroundGuardTests(TestCase):
    def test_physical_motion_and_escape_but_not_injected_input(self):
        takeover = Takeover(0, 0)
        takeover.mouse(500, 500, injected=True)
        takeover.mouse(525, 500, injected=False)
        takeover.escape(injected=True)
        self.assertFalse(takeover.interrupted.is_set())
        takeover.mouse(530, 500, injected=False)
        self.assertTrue(takeover.interrupted.is_set())
        takeover = Takeover(0, 0)
        takeover.escape(injected=False)
        self.assertTrue(takeover.interrupted.is_set())

    def test_interrupted_drag_releases_button_without_sending_more_motion(self):
        guard = TestGuard()
        events = drag_events([(i * 10, 30) for i in range(12)], [0, 0, 200, 100])
        recorded = []

        def inject(batch):
            recorded.append(batch)
            guard.interrupted.set()
            return len(batch)

        token = input_target.set(InputTarget((0, 0, 200, 100), lambda: None, "drag"))
        try:
            with patch("gemini_computer_use.input_devices.ForegroundGuard", return_value=guard), \
                    patch("gemini_computer_use.input_devices.user32.GetAsyncKeyState", return_value=0), \
                    patch("gemini_computer_use.input_devices._inject", side_effect=inject):
                with self.assertRaises(ActionRejected) as stopped:
                    send_input(events)
            self.assertEqual(stopped.exception.code, "user_takeover")
            self.assertTrue(stopped.exception.outcome_unknown)
            first, releases = recorded
            self.assertEqual(len(first), 4)
            self.assertEqual(len(releases), 1)
            self.assertEqual(releases[0].data.mouse.flags, _releases_for(first)[0].data.mouse.flags)
        finally:
            input_target.reset(token)

    def test_focus_loss_before_dispatch_sends_no_input(self):
        def lost_focus():
            raise ActionRejected("Foreground changed.", code="foreground_changed")

        token = input_target.set(InputTarget((0, 0, 10, 10), lost_focus, "text"))
        try:
            with patch("gemini_computer_use.input_devices.ForegroundGuard", return_value=TestGuard()), \
                    patch("gemini_computer_use.input_devices.user32.GetAsyncKeyState", return_value=0), \
                    patch("gemini_computer_use.input_devices._inject") as inject:
                with self.assertRaises(ActionRejected) as stopped:
                    send_input(text_events("fixture"))
            self.assertEqual(stopped.exception.code, "foreground_changed")
            inject.assert_not_called()
        finally:
            input_target.reset(token)

    def test_text_chunks_keep_surrogate_pairs_intact(self):
        events = text_events("1234567😀abc")
        chunks = _guarded_batches(events, "text")
        self.assertEqual([len(chunk) for chunk in chunks], [18, 6])
        self.assertEqual([event for chunk in chunks for event in chunk], events)
