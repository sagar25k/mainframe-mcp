"""Unit tests for JobRunner orchestration on top of JclWriter.

Mocks the JclWriter so tests don't touch the host. Each test fixes one
behavior of the underlying writer and asserts the JobRunner produces
the right tool-friendly outcome + history record.
"""
from __future__ import annotations

from typing import Iterable
from unittest.mock import MagicMock, patch

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core.jcl_writer import JclSubmitError, JobResult
from mainframe_mcp.core.job_runner import JobRunner


# ── fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture
def runner():
    cfg = Config()
    session = MagicMock()
    session.ensure_connected.return_value = None
    ispf = MagicMock()
    ispf._ensure_at_tso_ready = MagicMock()
    r = JobRunner(session, cfg, ispf)
    return r


@pytest.fixture
def writer():
    """Patch JclWriter constructor so the runner picks up our mock."""
    fake = MagicMock()
    with patch("mainframe_mcp.core.job_runner.JclWriter", return_value=fake):
        yield fake


# ── job id heuristic ──────────────────────────────────────────────────────


@pytest.mark.parametrize("token,expected", [
    ("JOB12345", True),
    ("JOB1234", True),
    ("TSU0001", True),
    ("STC04567", True),
    ("JES200012", True),
    ("JOB", False),
    ("JOB12", False),               # too short
    ("JOB12345678", False),         # too long
    ("LAST", False),
    ("WRITER01", False),
    ("ADCDA", False),
])
def test_looks_like_job_id(token, expected):
    assert JobRunner.looks_like_job_id(token) is expected


# ── submit ────────────────────────────────────────────────────────────────


def test_submit_records_job_id(runner, writer):
    writer.submit_dsn.return_value = "JOB01234"
    rec = runner.submit("ADCDA.MCPTEST.JCL(WALLOC)")
    assert rec.job_id == "JOB01234"
    assert rec.submitted_from == "ADCDA.MCPTEST.JCL(WALLOC)"
    assert rec.last_status == "SUBMITTED"
    assert runner.last_job() is rec
    assert len(runner.history()) == 1


def test_submit_propagates_jcl_error(runner, writer):
    writer.submit_dsn.side_effect = JclSubmitError("not in catalog")
    with pytest.raises(JclSubmitError, match="not in catalog"):
        runner.submit("BAD.DSN(X)")
    assert runner.last_job() is None  # nothing recorded on failure


def test_submit_then_resubmit_same_id_dedupes(runner, writer):
    writer.submit_dsn.side_effect = ["JOB01234", "JOB01234"]
    a = runner.submit("X.Y(A)")
    b = runner.submit("X.Y(B)")
    # The newer record replaces the older one for the same job id.
    assert a.job_id == b.job_id
    assert len(runner.history()) == 1
    assert runner.history()[0].submitted_from == "X.Y(B)"


# ── status ────────────────────────────────────────────────────────────────


def test_status_returns_label_and_updates_history(runner, writer):
    writer.submit_dsn.return_value = "JOB99999"
    rec = runner.submit("X.Y(M)")
    writer.status.return_value = "EXECUTING"
    out = runner.status("JOB99999")
    assert out == "EXECUTING"
    assert rec.last_status == "EXECUTING"


def test_status_for_unknown_job_returns_label_no_history(runner, writer):
    writer.status.return_value = "NOT FOUND"
    assert runner.status("JOB00000") == "NOT FOUND"
    assert runner.last_job() is None


# ── fetch_sysout ──────────────────────────────────────────────────────────


def test_fetch_sysout_clean_success_updates_record(runner, writer):
    writer.submit_dsn.return_value = "JOB10000"
    rec = runner.submit("X.Y(M)")
    writer.fetch_output.return_value = JobResult(text="OK", rc=0, abend=None)
    result = runner.fetch_sysout("JOB10000")
    assert result.rc == 0
    assert rec.last_status == "OUTPUT"
    assert rec.last_rc == 0
    assert rec.last_abend is None


def test_fetch_sysout_marks_failed_on_nonzero_rc(runner, writer):
    writer.submit_dsn.return_value = "JOB10001"
    rec = runner.submit("X.Y(M)")
    writer.fetch_output.return_value = JobResult(text=" RC=0008", rc=8, abend=None)
    runner.fetch_sysout("JOB10001")
    assert rec.last_rc == 8
    assert rec.last_status == "OUTPUT (FAILED)"


def test_fetch_sysout_marks_failed_on_abend(runner, writer):
    writer.submit_dsn.return_value = "JOB10002"
    rec = runner.submit("X.Y(M)")
    writer.fetch_output.return_value = JobResult(text=" S0C7", rc=4095, abend="S0C7")
    runner.fetch_sysout("JOB10002")
    assert rec.last_abend == "S0C7"
    assert rec.last_status == "OUTPUT (FAILED)"


# ── list / cancel ─────────────────────────────────────────────────────────


def test_list_my_jobs_refreshes_history(runner, writer):
    writer.submit_dsn.return_value = "JOB55555"
    rec = runner.submit("X.Y(M)")
    writer.list_my_jobs.return_value = [
        ("JOB55555", "ON OUTPUT QUEUE"),
        ("JOB66666", "EXECUTING"),
    ]
    jobs = runner.list_my_jobs()
    assert ("JOB55555", "ON OUTPUT QUEUE") in jobs
    assert rec.last_status == "ON OUTPUT QUEUE"


def test_cancel_marks_history_cancelled(runner, writer):
    writer.submit_dsn.return_value = "JOB77777"
    rec = runner.submit("X.Y(M)")
    writer.cancel.return_value = " READY"
    runner.cancel("JOB77777")
    assert rec.last_status == "CANCELLED"


def test_cancel_propagates_error(runner, writer):
    writer.cancel.side_effect = JclSubmitError("job not found")
    with pytest.raises(JclSubmitError):
        runner.cancel("JOB99999")
