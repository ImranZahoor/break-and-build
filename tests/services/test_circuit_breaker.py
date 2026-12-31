"""CircuitBreaker: pure logic, no I/O.

A fake clock (a mutable holder) stands in for time.monotonic so tests
advance time without sleeping.
"""

from services.feed_svc.circuit import CircuitBreaker


def make_clock(start: float = 0.0):
    clock = {"t": start}
    return clock, lambda: clock["t"]


def test_closed_allows_until_threshold():
    clock, now = make_clock()
    breaker = CircuitBreaker(fail_threshold=3, reset_seconds=10, now=now)

    assert breaker.allow() is True
    assert breaker.state == "closed"

    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "closed"
    breaker.record_failure()

    assert breaker.state == "open"
    assert breaker.allow() is False


def test_consecutive_reset_by_success():
    clock, now = make_clock()
    breaker = CircuitBreaker(fail_threshold=3, reset_seconds=10, now=now)

    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    breaker.record_failure()

    assert breaker.state == "closed"
    assert breaker.allow() is True


def test_open_fast_fails_until_reset():
    clock, now = make_clock()
    breaker = CircuitBreaker(fail_threshold=3, reset_seconds=10, now=now)

    breaker.record_failure()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "open"

    clock["t"] = 5.0
    assert breaker.allow() is False

    clock["t"] = 10.0
    assert breaker.allow() is True
    assert breaker.state == "half_open"


def test_half_open_success_closes():
    clock, now = make_clock()
    breaker = CircuitBreaker(fail_threshold=3, reset_seconds=10, now=now)

    breaker.record_failure()
    breaker.record_failure()
    breaker.record_failure()
    clock["t"] = 10.0
    assert breaker.allow() is True
    assert breaker.state == "half_open"

    breaker.record_success()

    assert breaker.state == "closed"
    assert breaker.allow() is True


def test_half_open_failure_reopens():
    clock, now = make_clock()
    breaker = CircuitBreaker(fail_threshold=3, reset_seconds=10, now=now)

    breaker.record_failure()
    breaker.record_failure()
    breaker.record_failure()
    clock["t"] = 10.0
    assert breaker.allow() is True
    assert breaker.state == "half_open"

    breaker.record_failure()

    assert breaker.state == "open"
    assert breaker.allow() is False

    clock["t"] = 19.9
    assert breaker.allow() is False

    clock["t"] = 20.0
    assert breaker.allow() is True
    assert breaker.state == "half_open"
