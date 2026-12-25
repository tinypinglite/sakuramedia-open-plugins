from __future__ import annotations

from sakuramedia_javbus_metadata.rate_limit import RateLimiter

from .helpers import FakeClock


def test_rate_limiter_spaces_requests() -> None:
    clock = FakeClock(now=0)
    limiter = RateLimiter(3, clock=clock, sleep=clock.sleep)
    limiter.wait()
    limiter.wait()
    limiter.wait()
    assert clock.sleeps == [3, 3]
