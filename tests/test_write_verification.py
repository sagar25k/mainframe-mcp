"""Post-submit verification + git rollback tests for write tools.

A write tool that submits JCL but cannot prove the host-side state
changed MUST NOT report success. These tests pin that contract using a
mocked dataset dispatcher: submit succeeds, verification returns the
desired host state, tool either commits or rolls back accordingly.
"""
from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

import mainframe_mcp.runtime as runtime_mod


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
    # Real git workspace (lightweight); real GitHelper. Mock only the
    # dataset dispatcher and the session.
    rt.session.ensure_connected = MagicMock(return_value=None)
    rt.datasets.read_member = MagicMock(return_value="old content\n")
    rt.datasets.put_member = MagicMock(return_value=None)
    rt.datasets.delete_member = MagicMock(return_value=None)
    # member_exists is the contract under test — set per-case.
    rt.datasets.member_exists = MagicMock(return_value=True)
    yield rt
    runtime_mod._runtime = None


def _token_from(text: str) -> str | None:
    m = re.search(r"token: (\S+)", text)
    return m.group(1) if m else None


# ── happy path: verification passes, commit stays ──────────────────────────


def test_apply_change_commits_when_member_exists_after_submit(rt):
    from mainframe_mcp.tools import write_tools

    rt.datasets.member_exists.return_value = True
    out = write_tools.edit_member("ADCDA.X(Y)", "new content\n", "edit")
    token = _token_from(out)
    apply_out = write_tools.confirm_change(token)
    assert apply_out.startswith("OK: applied")
    # Verification probe was made.
    rt.datasets.member_exists.assert_called_with("ADCDA.X(Y)")


# ── failure path: member not visible → rollback ───────────────────────────


def test_apply_change_rolls_back_when_member_absent_after_submit(rt):
    from mainframe_mcp.tools import write_tools

    rt.datasets.member_exists.return_value = False

    out = write_tools.edit_member("ADCDA.X(Y)", "new content\n", "edit")
    token = _token_from(out)
    # Capture HEAD AFTER the CONFIRM (snapshot commit may have landed
    # during edit_member). Rollback should restore to THIS sha, not to
    # the pre-edit_member state.
    sha_after_snapshot = rt.git.head_sha()

    apply_out = write_tools.confirm_change(token)

    assert apply_out.startswith("ERROR: WriteVerificationFailed")
    assert "rolled back" in apply_out
    assert rt.git.head_sha() == sha_after_snapshot


def test_apply_change_audit_records_error_outcome_on_verify_fail(rt):
    """tool_wrapper records the ERROR: response in the audit log."""
    import sqlite3

    from mainframe_mcp.tools import write_tools

    rt.datasets.member_exists.return_value = False
    out = write_tools.edit_member("ADCDA.X(Y)", "new\n", "edit")
    token = _token_from(out)
    write_tools.confirm_change(token)

    rows = sqlite3.connect(rt.cfg.safety.audit_log_path).execute(
        "SELECT tool_name, outcome FROM audit ORDER BY id"
    ).fetchall()
    # The confirm_change row outcome is 'error' (ERROR: prefix
    # in return string is mapped by the tool_wrapper).
    confirm_rows = [r for r in rows if r[0] == "confirm_change"]
    assert any(r[1] == "error" for r in confirm_rows)


def test_apply_change_rolls_back_when_verify_probe_raises(rt):
    """Exceptions from the verification probe also trigger rollback."""
    from mainframe_mcp.tools import write_tools

    rt.datasets.member_exists.side_effect = RuntimeError("LISTDS failed")
    out = write_tools.edit_member("ADCDA.X(Y)", "new\n", "edit")
    token = _token_from(out)
    sha_after_snapshot = rt.git.head_sha()
    apply_out = write_tools.confirm_change(token)

    assert "WriteVerificationFailed" in apply_out
    assert "verification probe raised" in apply_out
    assert rt.git.head_sha() == sha_after_snapshot


# ── delete verification ───────────────────────────────────────────────────


def test_delete_member_rolls_back_when_member_still_present(rt):
    from mainframe_mcp.tools import write_tools

    # Pretend the dataset has a workspace mirror so the delete commit happens.
    from mainframe_mcp.core.git_helper import safe_member_path
    path = safe_member_path(rt.git.workspace, "ADCDA.X", "Y")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("placeholder\n", encoding="utf-8")
    rt.git.commit_change("ADCDA.X", "Y", "stage workspace mirror")
    pre_sha = rt.git.head_sha()

    rt.datasets.member_exists.return_value = True  # still present == failure

    first = write_tools.delete_member("ADCDA.X(Y)", confirm_token="none")
    token = _token_from(first)
    apply_out = write_tools.delete_member("ADCDA.X(Y)", confirm_token=token)

    assert apply_out.startswith("ERROR: WriteVerificationFailed")
    assert "rolled back" in apply_out
    assert rt.git.head_sha() == pre_sha


def test_delete_member_commits_when_member_absent_after_submit(rt):
    from mainframe_mcp.tools import write_tools

    rt.datasets.member_exists.return_value = False  # gone == success

    first = write_tools.delete_member("ADCDA.X(Y)", confirm_token="none")
    token = _token_from(first)
    apply_out = write_tools.delete_member("ADCDA.X(Y)", confirm_token=token)

    assert apply_out.startswith("OK: deleted ADCDA.X(Y)")


# ── JES-unverifiable path (spool purged) ─────────────────────────────────
#
# When the spool can't be read (RC=None, no abend), put_member raises
# JclSubmitError with both abend_code and rc set to None. The write tool
# must NOT immediately return ERROR — instead fall through to the
# read-back probe. The probe is then the ground truth.


def test_apply_change_succeeds_when_spool_unreadable_but_member_present(rt):
    from mainframe_mcp.core.jcl_writer import JclSubmitError
    from mainframe_mcp.tools import write_tools

    rt.datasets.put_member.side_effect = JclSubmitError(
        "spool purged: status=NOT FOUND no rc",
        abend_code=None,
        rc=None,
    )
    rt.datasets.member_exists.return_value = True  # ground truth: write landed

    out = write_tools.edit_member("ADCDA.X(Y)", "new\n", "edit")
    token = _token_from(out)
    apply_out = write_tools.confirm_change(token)

    assert apply_out.startswith("OK: applied")
    assert "JES spool was unreadable" in apply_out
    assert "read-back probe" in apply_out


def test_apply_change_fails_when_spool_unreadable_and_member_absent(rt):
    from mainframe_mcp.core.jcl_writer import JclSubmitError
    from mainframe_mcp.tools import write_tools

    rt.datasets.put_member.side_effect = JclSubmitError(
        "spool purged: status=NOT FOUND no rc",
        abend_code=None,
        rc=None,
    )
    rt.datasets.member_exists.return_value = False  # ground truth: write missing

    out = write_tools.edit_member("ADCDA.X(Y)", "new\n", "edit")
    token = _token_from(out)
    sha_after_snapshot = rt.git.head_sha()
    apply_out = write_tools.confirm_change(token)

    assert apply_out.startswith("ERROR: WriteVerificationFailed")
    assert "JES detail" in apply_out  # the original purge message is preserved
    assert rt.git.head_sha() == sha_after_snapshot


def test_apply_change_returns_error_when_jcl_rc_nonzero(rt):
    """RC!=0 from spool: definitive JES failure — short-circuit, no verify."""
    from mainframe_mcp.core.jcl_writer import JclSubmitError
    from mainframe_mcp.tools import write_tools

    rt.datasets.put_member.side_effect = JclSubmitError(
        "RC=8 IEBGENER",
        abend_code=None,
        rc=8,
    )

    out = write_tools.edit_member("ADCDA.X(Y)", "new\n", "edit")
    token = _token_from(out)
    apply_out = write_tools.confirm_change(token)

    assert apply_out.startswith("ERROR:")
    assert "RC=8" in apply_out
    # read-back probe should NOT have been called — JES result was definitive.
    rt.datasets.member_exists.assert_not_called()


def test_apply_change_returns_error_on_abend_without_verify_call(rt):
    from mainframe_mcp.core.jcl_writer import JclSubmitError
    from mainframe_mcp.tools import write_tools

    rt.datasets.put_member.side_effect = JclSubmitError(
        "ABEND S0C7",
        abend_code="S0C7",
        rc=4095,
    )

    out = write_tools.edit_member("ADCDA.X(Y)", "new\n", "edit")
    token = _token_from(out)
    apply_out = write_tools.confirm_change(token)

    assert apply_out.startswith("ERROR:")
    assert "S0C7" in apply_out
    rt.datasets.member_exists.assert_not_called()


# ── git rollback primitive ────────────────────────────────────────────────


def test_git_reset_hard_to_returns_head_to_anchor(rt):
    """Direct test of the GitHelper rollback primitive."""
    rt.git.init_if_needed()
    anchor = rt.git.head_sha()

    # Make a commit to roll back over.
    rt.git.write_file("ADCDA.X", "Y", "test content\n")
    rt.git.commit_change("ADCDA.X", "Y", "test commit")
    assert rt.git.head_sha() != anchor

    rt.git.reset_hard_to(anchor)
    assert rt.git.head_sha() == anchor
