"""Session-establish hard-timeout + bounded-scrub/reconnect tests.

Pins the contract added after a live probe wedged in connect() +
_scrub_stale_prompts() — OUTSIDE the login() timeout wrapper. Evidence
of the gap: connect+scrub ran twice, s3270 respawned, no login-state
line emitted. The establish phase now has its own bounded budget,
bounded scrub loop, bounded reconnect, and progress logging.
"""
from __future__ import annotations

import time

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core import session as session_mod
from mainframe_mcp.core.exceptions import ConnectTimeout, SessionError
from mainframe_mcp.core.session import MainframeSession


class _Client:
    """Recording stand-in. ``screen`` drives scrub; ``connect_ok`` drives
    the reconnect path; ``connected`` drives connect()'s early-return."""

    def __init__(self, screen: str = "READY", *, connect_ok: bool = True,
                 connected: bool = False) -> None:
        self._screen = screen
        self._connect_ok = connect_ok
        self._connected = connected
        self.calls: list[str] = []

    def connect(self) -> bool:
        self.calls.append("connect")
        return self._connect_ok

    def isConnected(self) -> bool:
        return self._connected

    def waitForField(self) -> None:
        self.calls.append("waitForField")

    def getScreen(self) -> str:
        return self._screen

    def sendPA(self, n: int) -> None:
        self.calls.append(f"sendPA{n}")

    def clearScreen(self) -> None:
        self.calls.append("clearScreen")

    def disconnect(self) -> None:
        self.calls.append("disconnect")

    def endSession(self) -> None:
        self.calls.append("endSession")


def _session(budget: float = 0.5) -> MainframeSession:
    cfg = Config()
    cfg.session.connect_timeout_seconds = budget
    return MainframeSession(cfg)


# ── establish within budget ─────────────────────────────────────────────


def test_establish_fast_path_returns(monkeypatch):
    sess = _session(budget=2.0)
    sess._client = None
    monkeypatch.setattr(sess, "_establish", lambda b: "connected host:23")
    assert sess.connect() == "connected host:23"


def test_connect_early_returns_when_already_connected():
    sess = _session()
    sess._client = _Client(connected=True)
    assert sess.connect() == "already connected"


# ── establish exceeds budget ─────────────────────────────────────────────


def test_establish_timeout_raises_and_reaps(monkeypatch):
    client = _Client(connected=False)
    sess = _session(budget=0.2)
    sess._client = client  # present but not connected → connect() proceeds

    def _hang(budget):
        time.sleep(5.0)
        return "never"

    monkeypatch.setattr(sess, "_establish", _hang)

    t0 = time.monotonic()
    with pytest.raises(ConnectTimeout) as exc:
        sess.connect()
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    # Graceful close before reap.
    assert client.calls.index("disconnect") < client.calls.index("endSession")
    assert sess._client is None
    # Last establish state named for diagnosis.
    assert "state" in str(exc.value)
    assert "establish-start" in str(exc.value)


# ── scrub loop bounds ─────────────────────────────────────────────────────


def test_scrub_cap_raises_with_last_screen():
    # Screen always shows a stuck prompt → never settles.
    client = _Client(screen="IKJ56700A ENTER A SYSTEM OUTPUT CLASS")
    sess = _session()
    sess._client = client

    with pytest.raises(ConnectTimeout) as exc:
        sess._scrub_stale_prompts(deadline=time.monotonic() + 100.0)

    msg = str(exc.value)
    assert "did not settle" in msg
    assert "IKJ56700A" in msg                      # last screen captured
    # PA1 was issued each cycle (cap times), never settled.
    assert client.calls.count("sendPA1") == sess.SCRUB_MAX_CYCLES


def test_scrub_respects_deadline_below_cap():
    client = _Client(screen="IKJ56700A ENTER A SYSTEM OUTPUT CLASS")
    sess = _session()
    sess._client = client
    # Deadline already passed → must raise at cycle 0, not run the full cap.
    with pytest.raises(ConnectTimeout) as exc:
        sess._scrub_stale_prompts(deadline=time.monotonic() - 1.0)
    assert "cycle 0" in str(exc.value)


def test_scrub_settles_on_clean_screen():
    client = _Client(screen="READY")
    sess = _session()
    sess._client = client
    # Clean screen → returns without raising, no PA1 / CLEAR issued.
    sess._scrub_stale_prompts(deadline=time.monotonic() + 100.0)
    assert "sendPA1" not in client.calls
    assert "clearScreen" not in client.calls


def test_scrub_clears_hercules_banner_then_settles():
    # First poll shows banner, then settles — emulate by flipping screen.
    client = _Client(screen="HERCULES VERSION 4.0")
    sess = _session()
    sess._client = client

    calls = {"n": 0}
    orig = client.getScreen

    def _screen():
        calls["n"] += 1
        return "HERCULES VERSION 4.0" if calls["n"] == 1 else "READY"

    client.getScreen = _screen  # type: ignore[method-assign]
    sess._scrub_stale_prompts(deadline=time.monotonic() + 100.0)
    assert "clearScreen" in client.calls


# ── bounded reconnect ─────────────────────────────────────────────────────


def test_establish_reconnect_bounded_to_two_attempts(monkeypatch):
    sess = _session(budget=5.0)
    built: list[_Client] = []

    def _build():
        c = _Client(connect_ok=False)   # every connect fails
        built.append(c)
        return c

    monkeypatch.setattr(sess, "_build_client", _build)

    with pytest.raises(SessionError, match="failed after 2 attempt"):
        sess._establish(budget=5.0)

    # Exactly ESTABLISH_MAX_CONNECTS builds — no infinite respawn.
    assert len(built) == sess.ESTABLISH_MAX_CONNECTS == 2
    assert sess._client is None


def test_establish_succeeds_on_first_connect(monkeypatch):
    sess = _session(budget=5.0)
    client = _Client(screen="READY", connect_ok=True)
    monkeypatch.setattr(sess, "_build_client", lambda: client)

    result = sess._establish(budget=5.0)
    assert result.startswith("connected ")
    assert sess._phase_state == "establish-complete"
    # Only one connect attempt when the first succeeds.
    assert client.calls.count("connect") == 1


def test_establish_state_progresses_to_complete(monkeypatch):
    sess = _session(budget=5.0)
    client = _Client(screen="READY", connect_ok=True)
    monkeypatch.setattr(sess, "_build_client", lambda: client)
    sess._establish(budget=5.0)
    assert sess._phase_state == "establish-complete"


# ── configurable field wait + no-field fast-fail ─────────────────────────


def test_build_client_uses_field_wait_seconds_as_s3270_timeout(monkeypatch):
    captured: dict = {}

    class _Recorder:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(session_mod, "P3270Client", _Recorder)
    sess = _session()
    sess._cfg.session.field_wait_seconds = 7.0
    sess._build_client()
    # s3270 per-call wait is driven by field_wait_seconds, not the old 30.
    assert captured["timeoutInSec"] == 7


def test_wait_initial_field_fast_fails_on_blank_screen():
    client = _Client(screen="   \n   \n")   # TCP up, no 3270 field
    sess = _session()
    sess._client = client
    sess._cfg.session.field_wait_seconds = 10.0
    sess._set_phase_state("initial-screen")

    with pytest.raises(ConnectTimeout) as exc:
        sess._wait_initial_field(deadline=time.monotonic() + 100.0)

    msg = str(exc.value)
    assert "no 3270 field" in msg
    assert "VTAM" in msg
    assert "initial-screen" in msg


def test_wait_initial_field_passes_on_real_screen():
    client = _Client(screen="z/OS  Application Developer System")
    sess = _session()
    sess._client = client
    # Non-blank screen within deadline → no raise.
    sess._wait_initial_field(deadline=time.monotonic() + 100.0)
    assert "waitForField" in client.calls


def test_establish_fast_fails_before_scrub_on_no_field(monkeypatch):
    # Host connects but presents a blank screen → fail at initial-screen,
    # never advancing to scrub-cycle-0 (no budget burned on scrub).
    client = _Client(screen="", connect_ok=True)
    sess = _session(budget=5.0)
    monkeypatch.setattr(sess, "_build_client", lambda: client)

    with pytest.raises(ConnectTimeout, match="no 3270 field"):
        sess._establish(budget=5.0)

    # Phase stopped at initial-screen — scrub never ran.
    assert sess._phase_state == "initial-screen"
    assert "sendPA1" not in client.calls
    assert "clearScreen" not in client.calls
