"""Login hard-timeout + graceful-teardown robustness tests.

Pins the contract added after a live probe hung inside login() with no
upper time bound: login must complete within a budget, tear the s3270
subprocess down gracefully (disconnect before kill) on any failure
path, and reap the subprocess so no PID leaks.
"""
from __future__ import annotations

import time

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core import session as session_mod
from mainframe_mcp.core.exceptions import LoginError, LoginTimeout, ScreenTimeout
from mainframe_mcp.core.session import MainframeSession


class _RecordingClient:
    """Minimal stand-in for p3270.P3270Client that records teardown order."""

    def __init__(self, screen: str = "") -> None:
        self._screen = screen
        self.calls: list[str] = []

    def isConnected(self) -> bool:
        return True

    def waitForField(self) -> None:
        self.calls.append("waitForField")

    def getScreen(self) -> str:
        self.calls.append("getScreen")
        return self._screen

    def disconnect(self) -> None:
        self.calls.append("disconnect")

    def endSession(self) -> None:
        self.calls.append("endSession")


def _session_with_client(client, *, budget: float = 0.5) -> MainframeSession:
    cfg = Config()
    cfg.session.login_timeout_seconds = budget
    sess = MainframeSession(cfg)
    sess._client = client  # type: ignore[assignment]
    return sess


@pytest.fixture(autouse=True)
def _patch_keyring(monkeypatch):
    monkeypatch.setattr(session_mod.keyring, "get_password", lambda service, user: "cc")


# ── fast path ──────────────────────────────────────────────────────────────


def test_login_fast_path_returns_within_budget(monkeypatch):
    client = _RecordingClient()
    sess = _session_with_client(client, budget=2.0)
    monkeypatch.setattr(sess, "_login_drive", lambda u, p, b: f"logged in as {u}")

    result = sess.login("ADCDC")

    assert result == "logged in as ADCDC"
    # No teardown on success — client intact.
    assert sess._client is client
    assert "disconnect" not in client.calls
    assert "endSession" not in client.calls
    # Success resets the failure counter.
    assert sess._password_failures.get("ADCDC", 0) == 0


# ── hard timeout ─────────────────────────────────────────────────────────


def test_login_timeout_raises_and_reaps(monkeypatch):
    client = _RecordingClient()
    sess = _session_with_client(client, budget=0.2)

    def _hang(userid, password, budget):
        time.sleep(5.0)  # outlives the 0.2s budget + 0.5s join grace
        return "never"

    monkeypatch.setattr(sess, "_login_drive", _hang)

    t0 = time.monotonic()
    with pytest.raises(LoginTimeout) as exc:
        sess.login("ADCDC")
    elapsed = time.monotonic() - t0

    # Returned well before the 5s hang would have completed.
    assert elapsed < 3.0
    # Graceful close attempted BEFORE the subprocess reap.
    assert "disconnect" in client.calls
    assert "endSession" in client.calls
    assert client.calls.index("disconnect") < client.calls.index("endSession")
    # Subprocess reference cleared (no leftover PID).
    assert sess._client is None
    # Error names the last reached state for diagnosis.
    assert "state" in str(exc.value)


# ── failure path graceful close ──────────────────────────────────────────


def test_login_failure_path_graceful_close(monkeypatch):
    client = _RecordingClient()
    sess = _session_with_client(client, budget=2.0)

    def _boom(userid, password, budget):
        raise LoginError("RACF said no")

    monkeypatch.setattr(sess, "_login_drive", _boom)

    with pytest.raises(LoginError, match="RACF said no"):
        sess.login("ADCDC")

    # Same graceful-teardown path as timeout: disconnect before kill.
    assert client.calls.index("disconnect") < client.calls.index("endSession")
    assert sess._client is None


# ── per-step bounded wait captures state ─────────────────────────────────


def test_bounded_wait_captures_state_on_deadline():
    client = _RecordingClient(screen="TSO/E LOGON  Password ===>")
    sess = _session_with_client(client)
    sess._set_login_state("password-prompt")

    # Deadline already in the past → the post-wait check must fire.
    past_deadline = time.monotonic() - 1.0
    with pytest.raises(ScreenTimeout) as exc:
        sess._bounded_wait(past_deadline)

    msg = str(exc.value)
    assert "password-prompt" in msg            # WHERE it wedged
    assert "TSO/E LOGON" in msg                 # last screen captured


def test_bounded_wait_passes_when_within_deadline():
    client = _RecordingClient(screen="x")
    sess = _session_with_client(client)
    # Generous future deadline — must not raise.
    sess._bounded_wait(time.monotonic() + 10.0)
    assert "waitForField" in client.calls


# ── teardown ordering (direct) ───────────────────────────────────────────


def test_teardown_sends_disconnect_before_endsession():
    client = _RecordingClient()
    sess = _session_with_client(client)
    sess._teardown_after_login_failure()
    assert client.calls == ["disconnect", "endSession"]
    assert sess._client is None


def test_teardown_is_noop_when_no_client():
    sess = _session_with_client(None)
    # Should not raise.
    sess._teardown_after_login_failure()
    assert sess._client is None


def test_teardown_tolerates_disconnect_raising():
    client = _RecordingClient()

    def _raise():
        client.calls.append("disconnect")
        raise RuntimeError("socket already dead")

    client.disconnect = _raise  # type: ignore[method-assign]
    sess = _session_with_client(client)
    # endSession must still run + client cleared even if disconnect raises.
    sess._teardown_after_login_failure()
    assert "endSession" in client.calls
    assert sess._client is None
