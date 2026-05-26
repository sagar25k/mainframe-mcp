"""Unit tests for the Phase 4 job tools.

Drives the runtime singleton with a mocked JobRunner and confirms each
tool produces the right OK / REFUSED / CONFIRM / ERROR response string.
"""
from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

import mainframe_mcp.runtime as runtime_mod
from mainframe_mcp.core.jcl_writer import JclSubmitError, JobResult
from mainframe_mcp.core.job_runner import JobRecord


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("MAINFRAME_USERID", "ADCDA")
    monkeypatch.setenv("MAINFRAME_MODE", "WRITE")
    monkeypatch.chdir(tmp_path)

    cfg_yaml = tmp_path / "config.yaml"
    cfg_yaml.write_text(
        "scope:\n"
        "  allowed_datasets: ['ADCDA.*']\n"
        "  forbidden_patterns: ['SYS1.*']\n"
        "git:\n"
        f"  workspace_path: '{(tmp_path / 'ws').as_posix()}'\n"
        "  auto_commit: true\n"
        "  commit_author_name: 'test'\n"
        "  commit_author_email: 'test@example.com'\n"
        "safety:\n"
        "  audit_log_path: './audit.sqlite'\n"
        "  abend_lockout_calls: 3\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MAINFRAME_CONFIG", str(cfg_yaml))
    runtime_mod._runtime = None
    rt = runtime_mod.get_runtime()
    # Bypass real TN3270 session machinery — tool_wrapper calls
    # session.ensure_connected before each tool body.
    rt.session.ensure_connected = MagicMock(return_value=None)
    # Replace the runner with a mock for tool tests.
    rt.jobs = MagicMock()
    rt.jobs.last_job = MagicMock(return_value=None)
    yield rt
    runtime_mod._runtime = None


def _confirm_token(text: str) -> str | None:
    m = re.search(r"token: (\S+)", text)
    return m.group(1) if m else None


# ── submit_jcl ────────────────────────────────────────────────────────────


def test_submit_jcl_refuses_out_of_scope(rt):
    from mainframe_mcp.tools import job_tools

    out = job_tools.submit_jcl("SYS1.PARMLIB(IEFSSN00)")
    assert out.startswith("REFUSED:")
    assert "forbidden pattern" in out
    rt.jobs.submit.assert_not_called()


def test_submit_jcl_refuses_empty(rt):
    from mainframe_mcp.tools import job_tools

    out = job_tools.submit_jcl("   ")
    assert out.startswith("REFUSED:")


def test_submit_jcl_happy_path(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.submit.return_value = JobRecord(
        job_id="JOB01234",
        submitted_from="ADCDA.JCL(WALLOC)",
        last_status="SUBMITTED",
    )
    out = job_tools.submit_jcl("ADCDA.JCL(WALLOC)")
    assert out.startswith("OK: submitted ADCDA.JCL(WALLOC)")
    assert "job_id: JOB01234" in out


def test_submit_jcl_surfaces_jcl_error(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.submit.side_effect = JclSubmitError("not in catalog")
    out = job_tools.submit_jcl("ADCDA.MISSING(X)")
    assert out.startswith("ERROR:")
    assert "not in catalog" in out


# ── check_job ─────────────────────────────────────────────────────────────


def test_check_job_resolves_last_when_present(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.last_job.return_value = JobRecord(
        job_id="JOB99999", submitted_from="X.Y(M)"
    )
    rt.jobs.status.return_value = "EXECUTING"
    out = job_tools.check_job("last")
    assert "job_id=JOB99999" in out
    assert "status=EXECUTING" in out


def test_check_job_refuses_when_no_last(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.last_job.return_value = None
    out = job_tools.check_job("last")
    assert out.startswith("REFUSED:")
    assert "no last job" in out


def test_check_job_uppercases_job_id(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.status.return_value = "ON OUTPUT QUEUE"
    job_tools.check_job("job00123")
    rt.jobs.status.assert_called_once_with("JOB00123")


# ── fetch_sysout ──────────────────────────────────────────────────────────


def test_fetch_sysout_clean_success(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.fetch_sysout.return_value = JobResult(
        text=" IEF142I JOB SUCCESS - COND CODE 0000", rc=0, abend=None
    )
    out = job_tools.fetch_sysout("JOB01234")
    assert "rc=0" in out
    assert "abend=None" in out
    assert "ABEND DETECTED" not in out
    # purge happens after fetch
    rt.jobs.purge.assert_called_once_with("JOB01234")


def test_fetch_sysout_abend_trips_lockout(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.fetch_sysout.return_value = JobResult(
        text=" IEF142I STEP1 ABEND S0C7\n COND CODE 4095",
        rc=4095,
        abend="S0C7",
    )
    assert rt.abend_state.remaining == 0
    out = job_tools.fetch_sysout("JOB01235")
    assert "ABEND DETECTED" in out
    assert "S0C7" in out
    assert rt.abend_state.remaining > 0


def test_fetch_sysout_detects_abend_when_runner_missed_it(rt):
    """Belt-and-braces: if the runner's parser didn't tag the abend but the
    spool body contains an abend code, the tool catches it via detect_abend.
    """
    from mainframe_mcp.tools import job_tools

    rt.jobs.fetch_sysout.return_value = JobResult(
        text=" JOB FAILED WITH S0C4 SOMEWHERE", rc=None, abend=None
    )
    out = job_tools.fetch_sysout("JOB01236")
    assert "ABEND DETECTED" in out
    assert "S0C4" in out
    assert rt.abend_state.remaining > 0


def test_fetch_sysout_resolves_last(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.last_job.return_value = JobRecord(
        job_id="JOBABCDE", submitted_from="X.Y(M)"
    )
    rt.jobs.fetch_sysout.return_value = JobResult(text="ok", rc=0, abend=None)
    out = job_tools.fetch_sysout("last")
    assert "job_id=JOBABCDE" in out
    rt.jobs.fetch_sysout.assert_called_once_with("JOBABCDE", ddname="ALL")


# ── list_my_jobs ──────────────────────────────────────────────────────────


def test_list_my_jobs_empty(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.list_my_jobs.return_value = []
    out = job_tools.list_my_jobs()
    assert "no jobs on queue" in out


def test_list_my_jobs_with_results(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.list_my_jobs.return_value = [
        ("JOB01234", "ON OUTPUT QUEUE"),
        ("JOB01235", "EXECUTING"),
    ]
    out = job_tools.list_my_jobs()
    assert "2 job(s) on queue:" in out
    assert "JOB01234" in out
    assert "ON OUTPUT QUEUE" in out
    assert "JOB01235" in out
    assert "EXECUTING" in out


# ── cancel_job ────────────────────────────────────────────────────────────


def test_cancel_job_first_call_issues_token(rt):
    from mainframe_mcp.tools import job_tools

    out = job_tools.cancel_job("JOB01234", confirm_token="none")
    assert out.startswith("CONFIRM:")
    assert "job_id: JOB01234" in out
    assert _confirm_token(out) is not None
    rt.jobs.cancel.assert_not_called()


def test_cancel_job_second_call_with_token_cancels(rt):
    from mainframe_mcp.tools import job_tools

    first = job_tools.cancel_job("JOB01234", confirm_token="none")
    token = _confirm_token(first)
    second = job_tools.cancel_job("JOB01234", confirm_token=token)
    assert second.startswith("OK: cancel issued for JOB01234")
    rt.jobs.cancel.assert_called_once_with("JOB01234")


def test_cancel_job_token_replay_refused(rt):
    from mainframe_mcp.tools import job_tools

    first = job_tools.cancel_job("JOB01234", confirm_token="none")
    token = _confirm_token(first)
    job_tools.cancel_job("JOB01234", confirm_token=token)  # consume
    # Second use with same token should NOT cancel again — token is single-use.
    rt.jobs.cancel.reset_mock()
    out = job_tools.cancel_job("JOB01234", confirm_token=token)
    assert out.startswith("CONFIRM:")           # issues a NEW token instead
    rt.jobs.cancel.assert_not_called()


def test_cancel_job_token_mismatched_target_issues_new(rt):
    """Token for JOB01234 doesn't authorise cancel of JOB99999."""
    from mainframe_mcp.tools import job_tools

    first = job_tools.cancel_job("JOB01234", confirm_token="none")
    token = _confirm_token(first)
    out = job_tools.cancel_job("JOB99999", confirm_token=token)
    assert out.startswith("CONFIRM:")
    rt.jobs.cancel.assert_not_called()


def test_cancel_job_resolves_last(rt):
    from mainframe_mcp.tools import job_tools

    rt.jobs.last_job.return_value = JobRecord(
        job_id="JOBLASTX", submitted_from="X.Y(M)"
    )
    first = job_tools.cancel_job("last", confirm_token="none")
    assert "job_id: JOBLASTX" in first
    token = _confirm_token(first)
    job_tools.cancel_job("last", confirm_token=token)
    rt.jobs.cancel.assert_called_once_with("JOBLASTX")
