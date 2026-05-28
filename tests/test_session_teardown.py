"""Bounded-teardown + force-kill tests (FIX 1).

A wedged s3270 makes client.disconnect()/endSession() block on the pipe
read forever, hanging the process and defeating the bounded-session
design. _close_client caps the graceful close and force-kills the
subprocess via its Popen handle on overrun.
"""
from __future__ import annotations

import time

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core.session import MainframeSession


class _Subpro:
    """Stand-in for s3270's subprocess.Popen handle."""

    def __init__(self, *, wait_raises: bool = False) -> None:
        self.calls: list[str] = []
        self._wait_raises = wait_raises

    def terminate(self) -> None:
        self.calls.append("terminate")

    def kill(self) -> None:
        self.calls.append("kill")

    def wait(self, timeout=None):
        self.calls.append(f"wait({timeout})")
        if self._wait_raises:
            raise Exception("still running")
        return 0


class _S3270:
    def __init__(self, subpro) -> None:
        self.subpro = subpro


class _Client:
    """Graceful close records order; optional hang simulates a wedged s3270."""

    def __init__(self, *, hang: bool = False, subpro=None) -> None:
        self.calls: list[str] = []
        self._hang = hang
        self.s3270 = _S3270(subpro if subpro is not None else _Subpro())

    def disconnect(self) -> None:
        self.calls.append("disconnect")
        if self._hang:
            time.sleep(5.0)  # block past the teardown budget

    def endSession(self) -> None:
        self.calls.append("endSession")


def _session(budget: float = 0.5) -> MainframeSession:
    cfg = Config()
    cfg.session.teardown_timeout_seconds = budget
    return MainframeSession(cfg)


# ── graceful within budget ───────────────────────────────────────────────


def test_close_graceful_within_budget():
    client = _Client(hang=False)
    sess = _session(budget=2.0)
    how = sess._close_client(client)
    assert how == "graceful"
    # disconnect before endSession, no force-kill.
    assert client.calls == ["disconnect", "endSession"]
    assert client.s3270.subpro.calls == []


# ── graceful hangs → force-kill ──────────────────────────────────────────


def test_close_force_kills_when_graceful_hangs():
    subpro = _Subpro()
    client = _Client(hang=True, subpro=subpro)
    sess = _session(budget=0.3)

    t0 = time.monotonic()
    how = sess._close_client(client)
    elapsed = time.monotonic() - t0

    assert how == "forced"
    assert elapsed < 3.0                      # didn't wait out the 5s hang
    assert "terminate" in subpro.calls        # subprocess force-killed
    # wait() succeeded after terminate → kill not needed.
    assert any(c.startswith("wait(") for c in subpro.calls)


def test_close_escalates_to_kill_when_terminate_doesnt_reap():
    subpro = _Subpro(wait_raises=True)        # wait after terminate raises
    client = _Client(hang=True, subpro=subpro)
    sess = _session(budget=0.3)

    how = sess._close_client(client)
    assert how == "forced"
    assert "terminate" in subpro.calls
    assert "kill" in subpro.calls             # escalated


# ── force-kill safety ─────────────────────────────────────────────────────


def test_force_kill_safe_on_missing_subpro():
    class _NoSub:
        s3270 = None

    # Should not raise even when there's no subprocess handle.
    MainframeSession._force_kill_client(_NoSub())


def test_force_kill_safe_when_terminate_raises():
    class _DeadSubpro:
        def __init__(self):
            self.calls = []

        def terminate(self):
            self.calls.append("terminate")
            raise ProcessLookupError("already dead")

        def wait(self, timeout=None):
            raise Exception("no such process")

        def kill(self):
            self.calls.append("kill")
            raise ProcessLookupError("already dead")

    sub = _DeadSubpro()

    class _C:
        s3270 = _S3270(sub)

    # Already-dead process: all ops raise, must be swallowed (no exception).
    MainframeSession._force_kill_client(_C())
    assert "terminate" in sub.calls


# ── teardown integration ─────────────────────────────────────────────────


def test_teardown_after_login_failure_uses_bounded_close_and_clears():
    client = _Client(hang=False)
    sess = _session(budget=2.0)
    sess._client = client
    sess._teardown_after_login_failure()
    assert client.calls == ["disconnect", "endSession"]
    assert sess._client is None


def test_teardown_force_kills_wedged_client_and_clears():
    subpro = _Subpro()
    client = _Client(hang=True, subpro=subpro)
    sess = _session(budget=0.3)
    sess._client = client

    t0 = time.monotonic()
    sess._teardown_after_login_failure()
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0                  # bounded, didn't hang
    assert "terminate" in subpro.calls    # force-killed
    assert sess._client is None           # no PID leak left referenced
