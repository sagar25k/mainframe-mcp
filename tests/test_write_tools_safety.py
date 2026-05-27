"""Safety-side coverage for write_tools: abend lockout, delete cleanup.

Uses the runtime singleton with the dataset dispatcher monkeypatched to a
mock that simulates host responses. Avoids the live mainframe.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from mainframe_mcp.core.jcl_writer import JclSubmitError
import mainframe_mcp.runtime as runtime_mod


@pytest.fixture
def rt(tmp_path, monkeypatch):
    """Fresh runtime singleton with a workspace under tmp_path."""
    monkeypatch.setenv("MAINFRAME_USERID", "ADCDA")
    monkeypatch.setenv("MAINFRAME_MODE", "WRITE")
    monkeypatch.chdir(tmp_path)

    cfg_yaml = tmp_path / "config.yaml"
    cfg_yaml.write_text(
        "scope:\n"
        "  allowed_datasets: ['ADCDB.*']\n"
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
    runtime_mod._runtime = None  # force fresh init
    rt = runtime_mod.get_runtime()
    yield rt
    runtime_mod._runtime = None


def test_write_path_trips_abend_lockout_on_jcl_abend(rt):
    """An IEBGENER abend on the write path must trip the lockout state."""
    from mainframe_mcp.tools import write_tools

    rt.datasets.read_member = lambda _t: "old content\n"
    rt.datasets.put_member = MagicMock(
        side_effect=JclSubmitError(
            "IEBGENER write ADCDB.X(Y): job JOB01234 ABENDED S0C7 ...",
            abend_code="S0C7",
            rc=4095,
        )
    )

    assert rt.abend_state.remaining == 0
    out = write_tools.edit_member(
        "ADCDB.X(Y)", "new content\n", "whitespace tweak"
    )
    # First call returns a CONFIRM token; the apply hasn't happened yet.
    # Force the apply via confirm_change.
    import re

    token = re.search(r"token: (\S+)", out).group(1)
    apply_out = write_tools.confirm_change(token)
    assert "ABENDED S0C7" in apply_out or "S0C7" in apply_out
    # Lockout must now be active.
    assert rt.abend_state.remaining > 0


def test_write_path_no_lockout_trip_on_plain_rc_failure(rt):
    """Non-zero RC without an abend should NOT trip the lockout."""
    from mainframe_mcp.tools import write_tools

    rt.datasets.read_member = lambda _t: "old\n"
    rt.datasets.put_member = MagicMock(
        side_effect=JclSubmitError(
            "IEBGENER returned RC=8: space exhausted",
            abend_code=None,
            rc=8,
        )
    )

    out = write_tools.edit_member("ADCDB.X(Y)", "new\n", "edit")
    import re

    token = re.search(r"token: (\S+)", out).group(1)
    apply_out = write_tools.confirm_change(token)
    assert "RC=8" in apply_out
    assert rt.abend_state.remaining == 0


def test_write_refused_when_lockout_active(rt):
    """tool_wrapper consumes the lockout counter and refuses the call."""
    from mainframe_mcp.tools import write_tools

    rt.abend_state.trip("S0C7")
    out = write_tools.edit_member("ADCDB.X(Y)", "anything\n", "blocked")
    assert out.startswith("REFUSED:")
    assert "abend lockout active" in out


def test_delete_member_two_call_flow_no_dead_reissue(rt):
    """First call issues token; second consumes it; no duplicate re-issue."""
    from mainframe_mcp.tools import write_tools

    rt.datasets.delete_member = MagicMock(return_value=None)
    # Post-submit verification: member must be ABSENT after delete.
    rt.datasets.member_exists = MagicMock(return_value=False)

    out1 = write_tools.delete_member("ADCDB.X(Y)", confirm_token="none")
    assert out1.startswith("CONFIRM:")
    import re

    token = re.search(r"token: (\S+)", out1).group(1)

    out2 = write_tools.delete_member("ADCDB.X(Y)", confirm_token=token)
    assert out2.startswith("OK: deleted")
    rt.datasets.delete_member.assert_called_once_with("ADCDB.X(Y)")

    # After consume, the token is gone — no zombie re-issue.
    pending = rt.tokens.list_pending()
    assert all(p.target != "ADCDB.X(Y)" for p in pending)


def test_confirm_change_routes_delete_op_to_apply_delete(rt):
    """confirm_change(token) for a delete payload deletes once and removes the token."""
    from mainframe_mcp.tools import write_tools

    rt.datasets.delete_member = MagicMock(return_value=None)
    rt.datasets.member_exists = MagicMock(return_value=False)

    out1 = write_tools.delete_member("ADCDB.X(Y)", confirm_token="none")
    import re

    token = re.search(r"token: (\S+)", out1).group(1)
    out2 = write_tools.confirm_change(token)
    assert out2.startswith("OK: deleted")
    rt.datasets.delete_member.assert_called_once_with("ADCDB.X(Y)")
    # Second confirm_change with same token must refuse.
    out3 = write_tools.confirm_change(token)
    assert out3.startswith("REFUSED:")
