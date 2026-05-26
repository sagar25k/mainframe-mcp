from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from mainframe_mcp.config import Config, GitCfg
from mainframe_mcp.core.git_helper import GitHelper, safe_member_path


git_missing = shutil.which("git") is None


@pytest.fixture
def helper(tmp_path):
    cfg = Config()
    cfg.git = GitCfg(
        workspace_path=str(tmp_path / "ws"),
        auto_commit=True,
        commit_author_name="test",
        commit_author_email="test@example.com",
    )
    h = GitHelper(cfg=cfg)
    return h


def test_safe_member_path_sanitizes_pds():
    ws = Path("/tmp/ws")
    p = safe_member_path(ws, "ADCDB.SOURCE.COBOL", "PAY001")
    assert p == Path("/tmp/ws/ADCDB.SOURCE.COBOL/PAY001")


def test_safe_member_path_handles_seq():
    ws = Path("/tmp/ws")
    p = safe_member_path(ws, "ADCDB.SEQ", None)
    assert p == Path("/tmp/ws/ADCDB.SEQ")


@pytest.mark.skipif(git_missing, reason="git not on PATH")
def test_init_then_snapshot_then_commit(helper):
    helper.init_if_needed()
    assert (helper.workspace / ".git").exists()

    sha1 = helper.snapshot_before_write(
        "ADCDB.SOURCE.COBOL", "PAY001", "first content\n"
    )
    assert sha1 and len(sha1) >= 7

    # Re-snapshot identical content: no new commit, same HEAD.
    sha2 = helper.snapshot_before_write(
        "ADCDB.SOURCE.COBOL", "PAY001", "first content\n"
    )
    assert sha2 == sha1

    # Write a modification and commit it.
    helper.write_file("ADCDB.SOURCE.COBOL", "PAY001", "second content\n")
    sha3 = helper.commit_change("ADCDB.SOURCE.COBOL", "PAY001", "fix typo")
    assert sha3 != sha1


@pytest.mark.skipif(git_missing, reason="git not on PATH")
def test_diff_against_proposed_returns_unified(helper):
    helper.init_if_needed()
    helper.snapshot_before_write("ADCDB.X", "M", "line one\nline two\n")
    diff = helper.diff_against_proposed("ADCDB.X", "M", "line one\nline TWO\n")
    assert "-line two" in diff
    assert "+line TWO" in diff


def test_diff_against_proposed_no_baseline(helper):
    """When the member has never been snapshotted, diff is purely additive."""
    diff = helper.diff_against_proposed("ADCDB.X", "NEW", "fresh content\n")
    assert "+fresh content" in diff
