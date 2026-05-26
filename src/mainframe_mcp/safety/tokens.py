"""Single-use, time-bounded confirmation tokens.

Used by the CONFIRM tier: a write tool returns a token + diff, then
``confirm_change(token=...)`` actually performs the upload. Tokens expire
in ``safety.require_confirmation_token_minutes`` minutes (default 5) and
cannot be replayed.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class PendingChange:
    token: str
    expires_at: float
    target: str
    change_type: str
    description: str
    diff: str
    payload: dict[str, Any]


class TokenStore:
    """Thread-safe in-memory store of pending CONFIRM-tier changes."""

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl = float(ttl_seconds)
        self._items: dict[str, PendingChange] = {}
        self._lock = threading.Lock()

    def issue(
        self,
        *,
        target: str,
        change_type: str,
        description: str,
        diff: str,
        payload: dict[str, Any],
    ) -> PendingChange:
        token = secrets.token_urlsafe(12)
        now = time.monotonic()
        pending = PendingChange(
            token=token,
            expires_at=now + self._ttl,
            target=target,
            change_type=change_type,
            description=description,
            diff=diff,
            payload=payload,
        )
        with self._lock:
            self._purge_expired_locked(now)
            self._items[token] = pending
        return pending

    def consume(self, token: str) -> PendingChange | None:
        """Return and remove the pending change, or None if invalid/expired."""
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            item = self._items.pop(token, None)
        if item is None or item.expires_at < now:
            return None
        return item

    def reject(self, token: str) -> bool:
        with self._lock:
            return self._items.pop(token, None) is not None

    def peek(self, token: str) -> PendingChange | None:
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            return self._items.get(token)

    def list_pending(self) -> list[PendingChange]:
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            return list(self._items.values())

    def _purge_expired_locked(self, now: float) -> None:
        expired = [t for t, p in self._items.items() if p.expires_at < now]
        for t in expired:
            self._items.pop(t, None)
