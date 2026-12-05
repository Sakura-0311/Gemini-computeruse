"""Bounded execution of an allowlisted sequence of existing desktop methods."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic, sleep
from typing import Callable

from .desktop_auth import DesktopAuthorizationError
from .foreground_guard import ForegroundGuard
from .input_devices import ActionRejected
from .windows import WindowsObservationError


@dataclass(frozen=True)
class BatchStep:
    name: str
    action: Callable
    writes: bool = True


class BatchControl:
    def __init__(self, window: dict):
        self.rect = tuple(window["rect"])
        self.deadline = monotonic() + 30
        self.monitor = None

    def remaining(self) -> float:
        return max(0, self.deadline - monotonic())

    def start(self) -> None:
        try:
            self.monitor = ForegroundGuard(self.rect, overlay=False).__enter__()
        except OSError as error:
            raise ActionRejected("The foreground batch guard could not start.",
                                 code="foreground_guard_unavailable") from error

    def close(self) -> None:
        if self.monitor is not None:
            self.monitor.close()
            self.monitor = None

    def check(self) -> None:
        if self.monitor is not None:
            if self.monitor.interrupted.is_set():
                raise ActionRejected("The local user took over the desktop.", code="USER_INTERRUPTED")
            if not self.monitor.healthy:
                raise ActionRejected("The foreground batch guard stopped.", code="foreground_guard_unavailable")
        if not self.remaining():
            raise ActionRejected("The foreground batch ran out of time.", code="batch_timeout")

    @contextmanager
    def approval_window(self):
        self.check()
        self.close()
        try:
            yield
        finally:
            if self.remaining():
                self.start()


def require_visible(desktop, lease, name, automation_id, control_type, seconds, expected):
    result = desktop.verify_visible(lease, name, seconds, expected, automation_id=automation_id,
                                    control_type=control_type)
    if result["visible"] != expected or (not expected and result["scan_truncated"]):
        raise ActionRejected("The required UI state was not confirmed.", code="batch_verification_failed")
    return result


def wait_for(desktop, lease, title, selector, timeout_ms, settle_ms):
    initial = desktop.current(lease)
    deadline = monotonic() + timeout_ms / 1000
    steady = None
    while True:
        window = desktop.current(lease)
        desktop._same_geometry(initial, window)
        ready = title is None or title.casefold() in window["title"].casefold()
        if ready and selector is not None:
            name, automation_id, control_type = selector
            result = desktop.verify_visible(lease, name, 0, True, automation_id=automation_id,
                                            control_type=control_type)
            ready = result["visible"]
        now = monotonic()
        if ready:
            if steady is None or steady[0] != window["title"]:
                steady = (window["title"], now)
            if now - steady[1] >= settle_ms / 1000:
                return {"visible": True, "title": window["title"]}
        else:
            steady = None
        if now >= deadline:
            raise ActionRejected("The expected window state did not appear in time.", code="batch_verification_failed")
        sleep(min(0.05, deadline - now))


current_batch: ContextVar[BatchControl | None] = ContextVar("current_batch", default=None)


def run_batch(desktop, lease: str, steps: list[BatchStep]) -> dict:
    original = desktop.current(lease)
    batch = BatchControl(original)
    completed = []
    token = current_batch.set(batch)
    try:
        batch.start()
        for index, step in enumerate(steps):
            returned = False
            try:
                transition = step.name == "wait_for"
                next_is_wait = index + 1 < len(steps) and steps[index + 1].name == "wait_for"
                if transition:
                    desktop._same_geometry(original, desktop.current(lease))
                else:
                    desktop._same_target(lease, original)
                result = step.action(lease)
                returned = True
                if transition or next_is_wait:
                    after = desktop.current(lease)
                    desktop._same_geometry(original, after)
                    if transition:
                        if result["title"] != after["title"]:
                            raise ActionRejected("The window changed after the wait.", code="window_changed")
                        original = after
                else:
                    desktop._same_target(lease, original)
            except (ActionRejected, DesktopAuthorizationError, WindowsObservationError) as error:
                desktop.invalidate_observations()
                unknown = getattr(error, "outcome_unknown", False) or (returned and step.writes)
                failure = {"code": getattr(error, "code", None) or "batch_step_rejected",
                           "outcome": "unknown" if unknown else "not_executed"}
                if failure["code"] == "scope_not_granted":
                    failure.update(retryable=False, next="local_restart", message=str(error))
                return {"completed_steps": completed, "failed_index": index,
                        "failure": failure}
            completed.append({"index": index, "action": step.name,
                              **({"ocr": result} if step.name == "read_window_ocr" else
                                 {} if step.writes else {"visible": result["visible"]})})
        return {"completed_steps": completed, "failed_index": None}
    finally:
        batch.close()
        current_batch.reset(token)
