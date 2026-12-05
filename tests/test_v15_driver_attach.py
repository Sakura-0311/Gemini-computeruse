"""v1.5.2: one bounded retry when the Playwright driver dies before the handshake."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gemini_computer_use.browser import BrowserError, IsolatedBrowser, _driver_stderr_log


class FakeDriver:
    """A Playwright driver double that fails a fixed number of times before working."""

    def __init__(self, failures, message="Connection closed while reading from the driver"):
        self.failures = failures
        self.message = message
        self.starts = 0

    def start(self):
        self.starts += 1
        if self.failures > 0:
            self.failures -= 1
            raise Exception(self.message)
        return f"started-{self.starts}"


def make_factory(failures, message="Connection closed while reading from the driver"):
    drivers = []
    remaining = {"count": failures}

    def factory():
        driver = FakeDriver.__new__(FakeDriver)
        driver.message = message
        driver.starts = 0
        driver.failures = 0
        if remaining["count"] > 0:
            remaining["count"] -= 1
            driver.failures = 1
        drivers.append(driver)
        return driver

    return factory, drivers


class DriverAttachRetry(unittest.TestCase):
    def setUp(self):
        self.browser = IsolatedBrowser(["example.com"])

    def test_a_single_early_exit_is_retried_and_succeeds(self):
        factory, drivers = make_factory(1)
        with patch("gemini_computer_use.browser.time.sleep") as sleep:
            driver, started = self.browser._attach_driver(factory)
        self.assertEqual(started, "started-1")
        self.assertEqual(len(drivers), 2, "a fresh driver object is used for the retry")
        sleep.assert_called_once_with(IsolatedBrowser.DRIVER_RETRY_SECONDS)

    def test_a_persistent_exit_becomes_one_actionable_error(self):
        factory, drivers = make_factory(5)
        with patch("gemini_computer_use.browser.time.sleep"):
            with self.assertRaises(BrowserError) as caught:
                self.browser._attach_driver(factory)
        self.assertEqual(caught.exception.code, "driver_unavailable")
        self.assertEqual(len(drivers), IsolatedBrowser.DRIVER_ATTEMPTS)
        self.assertIn("could not be started", str(caught.exception))

    def test_an_unrelated_failure_is_not_retried(self):
        factory, drivers = make_factory(5, message="Executable doesn't exist at chrome.exe")
        with patch("gemini_computer_use.browser.time.sleep") as sleep:
            with self.assertRaises(Exception) as caught:
                self.browser._attach_driver(factory)
        self.assertEqual(str(caught.exception), "Executable doesn't exist at chrome.exe")
        self.assertEqual(len(drivers), 1)
        self.assertFalse(sleep.called)

    def test_the_retry_stays_bounded(self):
        self.assertLessEqual(IsolatedBrowser.DRIVER_ATTEMPTS, 2)
        self.assertLessEqual(IsolatedBrowser.DRIVER_RETRY_SECONDS, 1.0)


class DriverStderrLog(unittest.TestCase):
    def test_the_log_wrapper_never_breaks_a_start(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "nested" / "browser-driver.log"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"x" * 8)
            with _driver_stderr_log(path):
                pass
            self.assertTrue(path.exists())

    def test_a_broken_log_path_is_ignored(self):
        with TemporaryDirectory() as folder:
            blocker = Path(folder) / "blocker"
            blocker.write_text("not a directory", encoding="utf-8")
            with _driver_stderr_log(blocker / "browser-driver.log"):
                pass


if __name__ == "__main__":
    unittest.main()
