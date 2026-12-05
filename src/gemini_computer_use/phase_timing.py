"""Numeric phase durations scoped to a single tool dispatch."""

from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import perf_counter_ns


PHASES = frozenset({"policy_ms", "capture_ms", "uia_ms", "ocr_ms", "action_ms"})


@dataclass
class PhaseTiming:
    durations_ns: dict[str, int] = field(default_factory=dict)
    active: set[str] = field(default_factory=set)

    def milliseconds(self) -> dict[str, float]:
        return {phase: round(duration / 1_000_000, 3) for phase, duration in self.durations_ns.items()}


current_timing: ContextVar[PhaseTiming | None] = ContextVar("current_timing", default=None)


def timed(phase: str):
    if phase not in PHASES:
        raise ValueError("Unknown timing phase.")

    def decorate(function):
        @wraps(function)
        def measure(*args, **kwargs):
            timing = current_timing.get()
            if timing is None or phase in timing.active:
                return function(*args, **kwargs)
            timing.active.add(phase)
            started = perf_counter_ns()
            try:
                return function(*args, **kwargs)
            finally:
                timing.durations_ns[phase] = timing.durations_ns.get(phase, 0) + perf_counter_ns() - started
                timing.active.remove(phase)
        return measure
    return decorate
