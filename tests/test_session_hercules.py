"""Hercules IPL-banner recovery tests (FIX 2 + operator-guided advance).

The host presents the Hercules emulator splash ("My PC thinks it's a
MAINFRAME", S/370 ESA/390) X SYSTEM keyboard-locked on every fresh
TN3270 connect. Recovery: key-nudge (CLEAR/ENTER) to advance past the
splash to VTAM/ADCD logon, falling back to a new-session reconnect +
nudge. These tests pin: in-place nudge clears it; reconnect path clears
it; persistent banner → ConnectTimeout; normal logon untouched.
"""
from __future__ import annotations

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core import session as session_mod
from mainframe_mcp.core.exceptions import ConnectTimeout
from mainframe_mcp.core.session import MainframeSession


_HERCULES = (
    "Hercules Version 3.07\n"
    "  The S/370, ESA/390 and z/Architecture Emulator\n"
    "  My PC thinks it's a MAINFRAME\n"
    "  Copyright (C) 1999-2010 Roger Bowler, Jan Jaeger, and others\n"
)
_ADCD_LOGON = (
    "z/OS Z110S Level 0903\n"
    "  Application Developer System\n"
    '  Enter "LOGON" followed by the TSO userid.\n'
)


class _Client:
    """Banner client; flips to ``logon`` after ``flip_after`` key nudges."""

    def __init__(self, banner: str, *, logon: str | None = None,
                 flip_after: int | None = None, connect_ok: bool = True) -> None:
        self.banner = banner
        self.logon = logon
        self.flip_after = flip_after
        self._nudges = 0
        self._ok = connect_ok
        self.calls: list[str] = []

    def connect(self) -> bool:
        self.calls.append("connect")
        return self._ok

    def isConnected(self) -> bool:
        return False

    def waitForField(self) -> None:
        self.calls.append("wait")

    def getScreen(self) -> str:
        if (self.flip_after is not None and self.logon is not None
                and self._nudges >= self.flip_after):
            return self.logon
        return self.banner

    def clearScreen(self) -> None:
        self.calls.append("clear")
        self._nudges += 1

    def sendEnter(self) -> None:
        self.calls.append("enter")
        self._nudges += 1

    def sendPA(self, n: int) -> None:
        self.calls.append(f"PA{n}")

    def disconnect(self) -> None:
        self.calls.append("disconnect")

    def endSession(self) -> None:
        self.calls.append("endSession")


def _session() -> MainframeSession:
    cfg = Config()
    cfg.session.teardown_timeout_seconds = 1.0
    return MainframeSession(cfg)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    # Skip the nudge sleeps so tests run fast + deterministically.
    monkeypatch.setattr(session_mod.time, "sleep", lambda *a, **k: None)


# ── signature detection ───────────────────────────────────────────────────


def test_is_hercules_banner_detects_signatures():
    assert MainframeSession._is_hercules_banner(_HERCULES) is True
    assert MainframeSession._is_hercules_banner("My PC thinks it's a MAINFRAME") is True
    assert MainframeSession._is_hercules_banner("(C) Roger Bowler 2024") is True


def test_is_hercules_banner_false_on_adcd_logon():
    assert MainframeSession._is_hercules_banner(_ADCD_LOGON) is False
    assert MainframeSession._is_hercules_banner("READY") is False


def _queue(sess, clients):
    """Make _build_client pop sequentially from `clients`."""
    builds: list[_Client] = []

    def _build():
        c = clients[len(builds)]
        builds.append(c)
        return c

    sess._build_client = _build  # type: ignore[method-assign]
    return builds


# ── banner on connect 1 → logon on connect 2 ──────────────────────────────


def test_banner_then_logon_on_first_reconnect():
    sess = _session()
    c0 = _Client(_HERCULES)    # initial connect: banner
    c1 = _Client(_ADCD_LOGON)  # reconnect-attempt-1: logon
    builds = _queue(sess, [c0, c1])

    result = sess._establish(budget=90.0)

    assert result.startswith("connected ")
    assert sess._phase_state == "establish-complete"
    assert len(builds) == 2                 # initial + 1 reconnect
    assert "endSession" in c0.calls         # banner session reaped before reconnect


# ── banner persists 1,2,3 → logon on attempt 4 ────────────────────────────


def test_banner_persists_then_logon_on_fourth_connect():
    sess = _session()
    # initial banner + 3 reconnect-banners + 1 reconnect-logon.
    clients = [
        _Client(_HERCULES),  # initial
        _Client(_HERCULES),  # attempt-1
        _Client(_HERCULES),  # attempt-2
        _Client(_HERCULES),  # attempt-3
        _Client(_ADCD_LOGON),  # attempt-4 → logon
    ]
    builds = _queue(sess, clients)

    result = sess._establish(budget=90.0)

    assert result.startswith("connected ")
    assert sess._phase_state == "establish-complete"
    assert len(builds) == 5                 # initial + 4 reconnects
    # Every superseded client was reaped before the next (no PID pileup).
    for c in clients[:-1]:
        assert "endSession" in c.calls


# ── banner persists all attempts → ConnectTimeout, no PID leak ────────────


def test_banner_persists_all_attempts_raises():
    sess = _session()
    # initial + 4 reconnect attempts, all banner.
    clients = [_Client(_HERCULES) for _ in range(1 + sess.BANNER_RECONNECT_MAX_ATTEMPTS)]
    builds = _queue(sess, clients)

    with pytest.raises(ConnectTimeout, match="persisted after .* fresh reconnects"):
        sess._establish(budget=90.0)

    assert sess._phase_state == "all-attempts-exhausted-fail"
    assert len(builds) == 1 + sess.BANNER_RECONNECT_MAX_ATTEMPTS
    # Every attempt's s3270 reaped before the next → no accumulation.
    # All but the final (current) client must have been closed.
    for c in clients[:-1]:
        assert "endSession" in c.calls


# ── normal logon unaffected ────────────────────────────────────────────────


def test_normal_logon_no_reconnect():
    sess = _session()
    adcd = _Client(_ADCD_LOGON)
    builds = _queue(sess, [adcd])

    result = sess._establish(budget=90.0)

    assert result.startswith("connected ")
    assert sess._phase_state == "establish-complete"
    assert len(builds) == 1
    assert "disconnect" not in adcd.calls    # no reconnect happened
