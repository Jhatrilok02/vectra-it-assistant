"""Request deadline and circuit breaker for the OpenAI dependency.

Deadline: one time budget per request. Every external call gets at most the time that
is left, so a request really stops near its budget instead of a 504 being returned
while the worker thread keeps calling OpenAI in the background.

CircuitBreaker: after N consecutive OpenAI failures the circuit opens and requests are
answered immediately with the "raise a ticket" fallback instead of each waiting for a
timeout. After `reset_after_s` one trial call is let through (half-open); success
closes the circuit, failure re-opens it. In-process state: each worker learns
independently, which is acceptable for a fast-failing fallback.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable


class DeadlineExceeded(TimeoutError):
    pass


class Deadline:
    def __init__(self, budget_s: float, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._end = clock() + budget_s

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    def require(self, min_s: float, stage: str) -> float:
        """Returns the remaining budget, or raises if less than `min_s` is left for `stage`."""
        left = self.remaining()
        if left < min_s:
            raise DeadlineExceeded(f"not enough time left for {stage} ({left:.2f}s)")
        return left


class CircuitOpen(RuntimeError):
    pass


class CircuitBreaker:
    CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"

    def __init__(self, failure_threshold: int, reset_after_s: float, clock: Callable[[], float] = time.monotonic):
        self.failure_threshold = failure_threshold
        self.reset_after_s = reset_after_s
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._trial_in_flight = False

    @property
    def state(self) -> str:
        with self._lock:
            return self._state_unlocked()

    def _state_unlocked(self) -> str:
        if self._opened_at is None:
            return self.CLOSED
        if self._clock() - self._opened_at >= self.reset_after_s:
            return self.HALF_OPEN
        return self.OPEN

    def before_call(self) -> None:
        with self._lock:
            state = self._state_unlocked()
            if state == self.OPEN:
                raise CircuitOpen("dependency circuit is open")
            if state == self.HALF_OPEN:
                if self._trial_in_flight:
                    raise CircuitOpen("dependency circuit is half-open; trial call in progress")
                self._trial_in_flight = True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._trial_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            self._trial_in_flight = False
            self._failures += 1
            if self._opened_at is not None or self._failures >= self.failure_threshold:
                self._opened_at = self._clock()  # open, or re-open after a failed trial
