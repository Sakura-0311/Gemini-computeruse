from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from gemini_computer_use.phase_timing import PhaseTiming, current_timing, timed
from gemini_computer_use.state import LocalState


class PhaseTimingTests(TestCase):
    def test_nested_same_phase_counts_once_and_failed_phase_is_recorded(self):
        @timed("uia_ms")
        def read():
            raise RuntimeError("fixture")

        @timed("uia_ms")
        def inspect():
            read()

        timing = PhaseTiming()
        token = current_timing.set(timing)
        try:
            with patch("gemini_computer_use.phase_timing.perf_counter_ns", side_effect=[0, 2_000_000]):
                with self.assertRaises(RuntimeError):
                    inspect()
            self.assertEqual(timing.milliseconds(), {"uia_ms": 2.0})
            self.assertFalse(timing.active)
        finally:
            current_timing.reset(token)

    def test_concurrent_calls_have_private_phase_totals(self):
        @timed("capture_ms")
        def capture():
            return None

        def request(enabled):
            timing = PhaseTiming()
            token = current_timing.set(timing)
            try:
                if enabled:
                    capture()
                return set(timing.milliseconds())
            finally:
                current_timing.reset(token)

        with ThreadPoolExecutor(2) as workers:
            self.assertEqual(list(workers.map(request, (True, False))), [{"capture_ms"}, set()])

    def test_audit_keeps_duration_and_omits_unused_phases(self):
        with TemporaryDirectory() as folder:
            state = LocalState(Path(folder))
            state.audit("observe_screen", "L0", "success", 12,
                        phases={"capture_ms": 4.2, "ignored": 1.0})
            entry, = state.recent_audit(1)
        self.assertEqual(entry["duration_ms"], 12)
        self.assertEqual(entry["capture_ms"], 4.2)
        self.assertNotIn("ocr_ms", entry)
        self.assertNotIn("ignored", entry)
