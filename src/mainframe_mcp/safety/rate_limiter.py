"""Token-bucket rate limiter (blocking)."""
from __future__ import annotations

import threading
import time

from ..core.exceptions import RateLimitExceeded


class TokenBucket:
    def __init__(self, calls_per_minute: int, burst: int) -> None:
        self.rate = max(1, calls_per_minute) / 60.0
        self.capacity = max(1, burst)
        self._tokens = float(self.capacity)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
        self._last = now

    def acquire(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                self._refill()
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                needed = 1.0 - self._tokens
                wait = needed / self.rate
            if time.monotonic() + wait > deadline:
                raise RateLimitExceeded(
                    f"rate limit exceeded; would need to wait {wait:.1f}s"
                )
            time.sleep(min(wait, 0.5))
