from __future__ import annotations

import time

import pytest

from mainframe_mcp.core.exceptions import RateLimitExceeded
from mainframe_mcp.safety.rate_limiter import TokenBucket


def test_burst_then_throttle():
    bucket = TokenBucket(calls_per_minute=60, burst=3)
    start = time.monotonic()
    for _ in range(3):
        bucket.acquire(timeout=0.1)
    elapsed = time.monotonic() - start
    assert elapsed < 0.2


def test_timeout_raises():
    bucket = TokenBucket(calls_per_minute=60, burst=1)
    bucket.acquire(timeout=0.1)
    with pytest.raises(RateLimitExceeded):
        bucket.acquire(timeout=0.1)
