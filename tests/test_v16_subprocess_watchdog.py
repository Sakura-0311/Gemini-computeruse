"""Unit tests for the v1.6.1 subprocess watchdog / Job Object upgrades.

These exercise real Windows Job Object calls (this project is Windows-only) against
short-lived real child processes where practical, and inject a fake WorkerJob double
to deterministically exercise the "Job did not confirm in time" fallback path that
is impractical to trigger with a real process (TerminateProcess cannot be ignored).
Nothing here starts the private MCP listener or touches the production service.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from gemini_computer_use.background_worker import request_background
from gemini_computer_use.browser_host_client import HostedBrowser
from gemini_computer_use.capture_worker import CaptureWorker
from gemini_computer_use.core import Controls
from gemini_computer_use.ocr_worker import OcrWorker
from gemini_computer_use.state import LocalState
from gemini_computer_use.worker_job import WorkerJob


def _sleeper(seconds: float = 30.0) -> subprocess.Popen:
    """A real, short-lived child the test can safely confirm-kill."""
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


class _FakeJob:
    """A WorkerJob double that never confirms exit, to deterministically exercise
    the direct-kill fallback without depending on a real process ignoring a kill
    (which TerminateProcess cannot do, so that path can't be hit with a real Job)."""

    def __init__(self, *, add_ok: bool = True, confirmed: bool = False):
        self.add_ok = add_ok
        self.confirmed = confirmed
        self.add_calls: list[int] = []
        self.terminate_calls = 0
        self.wait_calls: list[float] = []
        self.stop_calls = 0

    def add_process(self, pid: int) -> None:
        self.add_calls.append(pid)
        if not self.add_ok:
            raise OSError("add failed")

    def terminate(self) -> None:
        self.terminate_calls += 1

    def wait_for_exit(self, timeout: float) -> bool:
        self.wait_calls.append(timeout)
        return self.confirmed

    def stop(self) -> None:
        self.stop_calls += 1


def _wait_until_dead(process: subprocess.Popen, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return True
        time.sleep(0.02)
    return process.poll() is not None


class CaptureWorkerJobTests(unittest.TestCase):
    @patch("gemini_computer_use.capture_worker.start_python_worker")
    def test_start_creates_a_dedicated_job_and_adds_the_process(self, mock_start):
        process = _sleeper()
        mock_start.return_value = process
        worker = CaptureWorker()
        try:
            worker._start()
            self.assertIsInstance(worker._job, WorkerJob)
            self.assertIs(worker._process, process)
        finally:
            worker._dispose()
            self.assertTrue(_wait_until_dead(process))

    @patch("gemini_computer_use.capture_worker.start_python_worker")
    def test_dispose_confirms_exit_through_the_real_job_and_clears_state(self, mock_start):
        process = _sleeper()
        mock_start.return_value = process
        worker = CaptureWorker()
        worker._start()
        worker._dispose()
        self.assertIsNone(worker._process)
        self.assertIsNone(worker._job)
        self.assertTrue(_wait_until_dead(process))

    @patch("gemini_computer_use.capture_worker.WorkerJob")
    @patch("gemini_computer_use.capture_worker.start_python_worker")
    def test_dispose_falls_back_to_a_direct_kill_when_the_job_never_confirms(self, mock_start, mock_job_cls):
        fake_job = _FakeJob(confirmed=False)
        mock_job_cls.return_value = fake_job
        process = _sleeper()
        mock_start.return_value = process
        worker = CaptureWorker()
        worker._start()
        self.assertIs(worker._job, fake_job)
        worker._dispose()
        self.assertEqual(fake_job.terminate_calls, 1)
        self.assertEqual(fake_job.stop_calls, 1, "the fake job's handle must still be released on the fallback path")
        self.assertIsNone(worker._process)
        self.assertIsNone(worker._job)
        self.assertTrue(_wait_until_dead(process), "the real process must still die via the direct-kill fallback")

    @patch("gemini_computer_use.capture_worker.WorkerJob")
    @patch("gemini_computer_use.capture_worker.start_python_worker")
    def test_dispose_still_releases_the_job_handle_when_confirmed(self, mock_start, mock_job_cls):
        # Regression guard for the handle-leak bug: wait_for_exit()==True must not
        # skip stop() -- terminate()/wait_for_exit() never close the Job handle.
        fake_job = _FakeJob(confirmed=True)
        mock_job_cls.return_value = fake_job
        process = _sleeper()
        mock_start.return_value = process
        worker = CaptureWorker()
        worker._start()
        worker._dispose()
        self.assertEqual(fake_job.stop_calls, 1, "stop() must run even when wait_for_exit() confirmed")
        process.kill()
        process.wait(timeout=3)


class OcrWorkerJobTests(unittest.TestCase):
    def test_recognize_setup_creates_a_dedicated_job(self):
        # worker_job.WorkerJob/start_python_worker are imported locally inside
        # recognize(), not as module attributes of ocr_worker -- so this test
        # builds the same real Job wiring recognize() would, directly.
        process = _sleeper()
        worker = OcrWorker()
        worker._process = process
        job = WorkerJob()
        job.add_process(process.pid)
        worker._job = job
        worker._dispose()
        self.assertIsNone(worker._process)
        self.assertIsNone(worker._job)
        self.assertTrue(_wait_until_dead(process))

    def test_dispose_falls_back_and_raises_only_when_the_kill_itself_cannot_be_confirmed(self):
        fake_job = _FakeJob(confirmed=False)
        process = _sleeper()
        worker = OcrWorker()
        worker._process = process
        worker._job = fake_job
        worker._dispose()  # A real process dies promptly under kill(); no raise expected.
        self.assertEqual(fake_job.terminate_calls, 1)
        self.assertEqual(fake_job.stop_calls, 1)
        self.assertIsNone(worker._process)
        self.assertTrue(_wait_until_dead(process))

    def test_dispose_still_releases_the_job_handle_when_confirmed(self):
        fake_job = _FakeJob(confirmed=True)
        process = _sleeper()
        worker = OcrWorker()
        worker._process = process
        worker._job = fake_job
        worker._dispose()
        self.assertEqual(fake_job.stop_calls, 1, "stop() must run even when wait_for_exit() confirmed")
        process.kill()
        process.wait(timeout=3)


class BackgroundWorkerJobTests(unittest.TestCase):
    def test_request_background_rejects_an_invalid_operation_without_starting_a_worker(self):
        with self.assertRaises(Exception):
            request_background("not-a-real-operation", {})

    @patch("gemini_computer_use.background_worker.WorkerJob")
    @patch("gemini_computer_use.background_worker.start_python_worker")
    def test_finally_block_confirms_through_the_fake_job_before_falling_back(self, mock_start, mock_job_cls):
        fake_job = _FakeJob(confirmed=False)
        mock_job_cls.return_value = fake_job
        process = _sleeper()
        mock_start.return_value = process
        try:
            request_background("inspect", {"window": {"hwnd": 999999}, "max_nodes": 10, "max_depth": 2})
        except Exception:
            pass  # The fake process never answers a real request; only the cleanup path matters here.
        self.assertGreaterEqual(fake_job.terminate_calls, 1)
        self.assertGreaterEqual(fake_job.stop_calls, 1)
        self.assertTrue(_wait_until_dead(process))


class BrowserHostTerminateTests(unittest.TestCase):
    def test_terminate_returns_true_immediately_for_an_already_exited_process(self):
        from gemini_computer_use.browser_host_client import _terminate

        process = _sleeper(0.01)
        process.wait(timeout=3)
        self.assertTrue(_terminate(process))

    def test_terminate_confirms_a_real_process_promptly(self):
        from gemini_computer_use.browser_host_client import _terminate

        process = _sleeper()
        self.assertTrue(_terminate(process))
        self.assertIsNotNone(process.poll())

    def test_driver_exit_watcher_reaps_host_and_its_job_without_another_call(self):
        browser = HostedBrowser(["example.com"], stub=True, headless=True)
        disconnected = threading.Event()
        browser.on_disconnect = disconnected.set
        try:
            browser.start()
            host, job = browser._process, browser._job
            with _sleeper() as driver, _sleeper() as descendant:
                job.add_process(driver.pid)
                job.add_process(descendant.pid)
                watch = threading.Thread(target=browser._watch_driver, args=(host, job, driver.pid), daemon=True)
                watch.start()
                driver.kill()
                self.assertTrue(disconnected.wait(5))
                watch.join(3)
                self.assertIsNotNone(host.poll())
                self.assertIsNotNone(descendant.poll())
                self.assertFalse(browser.running)
            self.assertEqual(browser.start(), {"state": "ready"})
            self.assertEqual(browser.blob(), b"\x00stub\xff")
        finally:
            browser.close()

    def test_browser_start_reclaims_stale_driver_and_grant_before_starting_a_new_session(self):
        with TemporaryDirectory() as temporary:
            state = LocalState(Path(temporary))
            state.initialize()
            state.config["browser_allowed_hosts"] = ["example.com"]
            controls = Controls(state)
            browser = controls.browser
            browser._stub = True
            try:
                with patch.object(controls.desktop, "authorize_mcp_action", return_value="fixture-task"):
                    previous = controls.worker.submit(controls.start_browser).result(5)
                    host = browser._process
                    with _sleeper() as driver, _sleeper() as descendant:
                        browser._job.add_process(driver.pid)
                        browser._job.add_process(descendant.pid)
                        browser._driver_pid = driver.pid
                        driver.kill()
                        driver.wait(3)
                        current = controls.worker.submit(controls.start_browser).result(8)
                        self.assertIsNotNone(host.poll())
                        self.assertIsNotNone(descendant.poll())
                    self.assertNotEqual(previous["lease"], current["lease"])
                    self.assertEqual(controls.browser_grant, current["lease"])
                    self.assertEqual(browser.blob(), b"\x00stub\xff")
            finally:
                controls.shutdown()


class ControlsStopConfirmedCleanupTests(unittest.TestCase):
    def test_stop_closes_the_worker_job_handle_and_returns_promptly(self):
        with TemporaryDirectory() as temporary:
            controls = Controls(LocalState(Path(temporary)))
            try:
                started = time.monotonic()
                controls.stop()
                elapsed = time.monotonic() - started
                self.assertTrue(controls.stopped.is_set())
                # stop() must stay fast: the confirm-then-close cascade uses a short
                # bounded wait, and idle worker cleanup is scheduled, not inline.
                self.assertLess(elapsed, 2.0)
                # The global Job handle must be closed after stop() -- add_process
                # on a closed WorkerJob raises OSError.
                with self.assertRaises(OSError):
                    controls._worker_job.add_process(__import__("os").getpid())
            finally:
                controls.shutdown()

    def test_idle_worker_cleanup_does_not_raise_when_nothing_was_ever_started(self):
        with TemporaryDirectory() as temporary:
            controls = Controls(LocalState(Path(temporary)))
            try:
                controls._confirm_idle_worker_cleanup()  # Must not raise.
            finally:
                controls.shutdown()


if __name__ == "__main__":
    unittest.main()
