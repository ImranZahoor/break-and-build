"""Hand-rolled circuit breaker: closed / open / half-open.

Pure logic, no I/O. The clock is injected so tests can control time
without sleeping; production code passes time.monotonic (the default).
"""

import time
from typing import Callable

_CLOSED = "closed"
_OPEN = "open"
_HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        fail_threshold: int,
        reset_seconds: float,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fail_threshold = fail_threshold
        self._reset_seconds = reset_seconds
        self._now = now
        self._state = _CLOSED
        self._consecutive_failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        return self._state

    def allow(self) -> bool:
        if self._state == _CLOSED:
            return True

        if self._state == _OPEN:
            assert self._opened_at is not None
            if self._now() - self._opened_at >= self._reset_seconds:
                self._state = _HALF_OPEN
                return True
            return False

        # half-open: a trial is already outstanding until resolved.
        return False

    def record_success(self) -> None:
        self._consecutive_failures = 0
        if self._state == _HALF_OPEN:
            self._state = _CLOSED

    def record_failure(self) -> None:
        self._consecutive_failures += 1

        if self._state == _HALF_OPEN:
            self._open()
            return

        if self._consecutive_failures >= self._fail_threshold:
            self._open()

    def _open(self) -> None:
        self._state = _OPEN
        self._opened_at = self._now()
