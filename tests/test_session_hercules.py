"""Hercules IPL-banner reconnect tests (FIX 2).

The plugin sometimes lands on the Hercules emulator console banner
instead of the ADCD logon screen. Correct recovery (confirmed manually)
is ONE disconnect+reconnect, which drives past the banner to the real
logon. These tests pin: banner→reconnect→logon proceeds; banner
persists→ConnectTimeout; normal logon is unaffected.
"""
from __future__ import annotations

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core.exceptions import ConnectTimeout
from mainframe_mcp.core.session import MainframeSession


_HERCULES = (
    "Hercules Version 4.6\n"
    "(C) Copyright Roger Bowler\n"
    "  My PC thinks it's a MAINFRAME\n"
    "  ESA/390 and z/Architecture\n"
)
_ADCD_LOGON = (
    "z/OS Z110S Level 0903\n"
    "  Application Developer System\n"
    '  Enter "LOGON" followed by the TSO userid.\n'
)


class _HClient:
    def __init__(self, screen: str, *, connect_ok: bool = True) -> None:
        self.screen = screen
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
        return self.screen

    def sendPA(self, n: int) -> None:
        self.calls.append(f"PA{n}")

    def clearScreen(self) -> None:
        self.calls.append("clear")

    def disconnect(self) -> None:
        self.calls.append("disconnect")

    def endSession(self) -> None:
        self.calls.append("endSession")


def _session() -> MainframeSession:
    cfg = Config()
    cfg.session.teardown_timeout_seconds = 1.0
    cfg.session.connect_timeout_seconds = 5.0
    return MainframeSession(cfg)


def _queue_build(sess, clients):
    it = iter(clients)
    sess._build_client = lambda: next(it)  # type: ignore[method-assign]


# ── signature detection ───────────────────────────────────────────────────


def test_is_hercules_banner_detects_signatures():
    assert MainframeSession._is_hercules_banner(_HERCULES) is True
    assert MainframeSession._is_hercules_banner("My PC thinks it's a MAINFRAME") is True
    assert MainframeSession._is_hercules_banner("(C) Roger Bowler 2024") is True


def test_is_hercules_banner_false_on_adcd_logon():
    assert MainframeSession._is_hercules_banner(_ADCD_LOGON) is False
    assert MainframeSession._is_hercules_banner("READY") is False


# ── banner → reconnect → logon ─────────────────────────────────────────────


def test_banner_reconnect_reaches_adcd_logon():
    sess = _session()
    herc = _HClient(_HERCULES)
    adcd = _HClient(_ADCD_LOGON)
    builds: list[_HClient] = []

    def _build():
        c = [herc, adcd][len(builds)]
        builds.append(c)
        return c

    sess._build_client = _build  # type: ignore[method-assign]

    result = sess._establish(budget=5.0)

    assert result.startswith("connected ")
    assert sess._phase_state == "establish-complete"
    # Exactly two clients: initial (banner) + one reconnect (logon).
    assert len(builds) == 2
    assert builds[0] is herc and builds[1] is adcd
    # The banner connection was closed during reconnect.
    assert "disconnect" in herc.calls


# ── banner persists → ConnectTimeout ───────────────────────────────────────


def test_banner_persists_after_reconnect_raises():
    sess = _session()
    herc1 = _HClient(_HERCULES)
    herc2 = _HClient(_HERCULES)   # still the banner after reconnect
    _queue_build(sess, [herc1, herc2])

    with pytest.raises(ConnectTimeout, match="Hercules IPL banner persisted"):
        sess._establish(budget=5.0)

    assert sess._phase_state == "still-hercules-fail"


# ── normal logon unaffected ────────────────────────────────────────────────


def test_normal_logon_no_reconnect():
    sess = _session()
    adcd = _HClient(_ADCD_LOGON)
    builds: list[_HClient] = []

    def _build():
        builds.append(adcd)
        return adcd

    sess._build_client = _build  # type: ignore[method-assign]

    result = sess._establish(budget=5.0)

    assert result.startswith("connected ")
    assert sess._phase_state == "establish-complete"
    # No Hercules banner → no reconnect → built exactly once.
    assert len(builds) == 1
    assert "disconnect" not in adcd.calls
