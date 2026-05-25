"""Tracks abend lockout state across tool calls."""
from __future__ import annotations

import threading


class AbendLockoutState:
    def __init__(self, lockout_calls: int) -> None:
        self._max = max(0, lockout_calls)
        self._remaining = 0
        self._last_code: str | None = None
        self._lock = threading.Lock()

    def trip(self, code: str) -> None:
        with self._lock:
            self._remaining = self._max
            self._last_code = code

    def consume(self) -> tuple[bool, str | None]:
        """Returns (locked_out, code). When locked_out, decrements counter."""
        with self._lock:
            if self._remaining <= 0:
                return False, None
            self._remaining -= 1
            return True, self._last_code

    def clear(self) -> None:
        with self._lock:
            self._remaining = 0
            self._last_code = None

    @property
    def remaining(self) -> int:
        return self._remaining
