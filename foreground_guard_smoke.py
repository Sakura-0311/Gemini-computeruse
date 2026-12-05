"""Exercise real Windows hook and overlay lifetime with a simulated takeover."""

from ctypes import WinDLL, wintypes
from math import ceil
from statistics import median
from threading import Event, Thread
from time import perf_counter
from unittest.mock import patch

from gemini_computer_use import foreground_guard as native
from gemini_computer_use.foreground_guard import ForegroundGuard, InputTarget, input_target
from gemini_computer_use.input_devices import ActionRejected, drag_events, send_input
from gemini_computer_use.windows import WindowsObserver, _client_bounds
from p1_performance_smoke import fixture_window


def check_overlay(rect):
    user = WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    user.IsWindow.argtypes = (wintypes.HWND,)
    user.IsWindow.restype = wintypes.BOOL
    prior = user.GetForegroundWindow()
    created = []
    create = native._create
    left, top, right, bottom = rect
    points = ((left + 1, (top + bottom) // 2), ((left + right) // 2, top + 1))
    user.WindowFromPoint.argtypes = (wintypes.POINT,)
    user.WindowFromPoint.restype = wintypes.HWND
    before = [user.WindowFromPoint(wintypes.POINT(*point)) for point in points]
    assert all(before), "The native desktop returned no underlying hit windows."

    def track(*args):
        window = create(*args)
        created.append(window)
        return window

    with patch.object(native, "_create", side_effect=track):
        with ForegroundGuard(tuple(rect)) as guard:
            assert guard.healthy and len(created) == 4 and all(user.IsWindow(item) for item in created)
            assert user.GetForegroundWindow() == prior
            after = [user.WindowFromPoint(wintypes.POINT(*point)) for point in points]
            assert after == before and not set(after).intersection(created), "Overlay blocked an underlying hit window."
    assert not any(user.IsWindow(item) for item in created)


def interruption_sample(rect, *, escape):
    delivery_started = Event()
    sample = []
    batches = []
    guard = ForegroundGuard(tuple(rect))

    def simulate():
        if delivery_started.wait(1):
            sample.append(perf_counter())
            if escape:
                guard.takeover.escape(injected=False)
            else:
                x, y = guard.takeover.origin
                guard.takeover.mouse(x + 30, y, injected=False)

    def inject(batch):
        batches.append(batch)
        if len(batches) == 1:
            delivery_started.set()
            # Deliver the simulated event while the first batch is in flight.
            assert guard.interrupted.wait(0.5)
        return len(batch)

    token = input_target.set(InputTarget(tuple(rect), lambda: None, "drag"))
    worker = Thread(target=simulate, daemon=True)
    worker.start()
    try:
        with patch("gemini_computer_use.input_devices.ForegroundGuard", return_value=guard), \
                patch("gemini_computer_use.input_devices.user32.GetAsyncKeyState", return_value=0), \
                patch("gemini_computer_use.input_devices._inject", side_effect=inject):
            try:
                send_input(drag_events([(x, 40) for x in range(20, 140, 10)], [0, 0, 200, 100]))
            except ActionRejected as error:
                assert error.code == "user_takeover" and error.outcome_unknown
            else:
                raise AssertionError("The interrupted drag reported success.")
            elapsed = (perf_counter() - sample[0]) * 1000
            assert [len(batch) for batch in batches] == [4, 1], "Only the cleanup release may follow takeover"
            return elapsed
    finally:
        input_target.reset(token)
        worker.join(1)


def main():
    if not WindowsObserver().is_interactive():
        raise RuntimeError("The native guard fixture requires the interactive Windows desktop.")
    with fixture_window() as (hwnd, call, topmost):
        topmost(True)
        rect = _client_bounds(hwnd)
        call(check_overlay, rect)
        measurements = sorted(interruption_sample(rect, escape=index % 2 == 1) for index in range(20))
    p95 = measurements[ceil(0.95 * len(measurements)) - 1]
    print(f"Native overlay and hooks, simulated takeover: 20 samples, "
          f"P50 {median(measurements):.3f} ms, P95 {p95:.3f} ms.")
    assert p95 <= 50


if __name__ == "__main__":
    main()
