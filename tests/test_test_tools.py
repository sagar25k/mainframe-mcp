"""Tests for the Phase 5 test tools (record / replay / compare).

Driven via the runtime singleton with a mocked TN3270 session that
returns canned screens on demand. No mainframe is touched.
"""
from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

import mainframe_mcp.runtime as runtime_mod
from mainframe_mcp.core.baselines import FrameAction


# ── runtime fixture with mock session ─────────────────────────────────────


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("MAINFRAME_USERID", "ADCDA")
    monkeypatch.setenv("MAINFRAME_MODE", "TEST")
    monkeypatch.chdir(tmp_path)

    cfg_yaml = tmp_path / "config.yaml"
    cfg_yaml.write_text(
        "git:\n"
        f"  workspace_path: '{(tmp_path / 'ws').as_posix()}'\n"
        "  commit_author_name: 'test'\n"
        "  commit_author_email: 'test@example.com'\n"
        "safety:\n"
        "  audit_log_path: './audit.sqlite'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MAINFRAME_CONFIG", str(cfg_yaml))
    runtime_mod._runtime = None
    rt = runtime_mod.get_runtime()
    # Bypass real TN3270 — tool_wrapper calls ensure_connected before each tool.
    rt.session.ensure_connected = MagicMock(return_value=None)
    rt.session.get_raw_screen = MagicMock(return_value="")
    rt.session.send_aid = MagicMock()
    rt.session.send_text = MagicMock()
    # Baselines under tmp_path so we don't pollute the repo's tests/baselines.
    from mainframe_mcp.core.baselines import BaselineStore

    rt.baselines = BaselineStore(tmp_path / "baselines")
    yield rt
    runtime_mod._runtime = None


def _set_screen(rt, rows: list[str]) -> None:
    # 24-row text — pad / truncate so format_screen produces 24 rows.
    body = "\n".join(rows + [""] * max(0, 24 - len(rows)))
    rt.session.get_raw_screen.return_value = body


# ── capture_baseline ──────────────────────────────────────────────────────


def test_capture_baseline_creates_file_on_first_call(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["READY"])
    out = test_tools.capture_baseline("nav1", "ISPF startup")
    assert out.startswith("OK: captured frame 1")
    assert rt.baselines.exists("nav1")


def test_capture_baseline_appends_frames(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["READY"])
    test_tools.capture_baseline("nav1", "first")
    rt.last_action = FrameAction(kind="text", value="ISPF")
    _set_screen(rt, ["ISPF primary option menu"])
    out = test_tools.capture_baseline("nav1")
    assert "frame 2" in out
    loaded = rt.baselines.load("nav1")
    assert len(loaded.frames) == 2
    assert loaded.frames[0].action.kind == "none"
    assert loaded.frames[1].action == FrameAction(kind="text", value="ISPF")


def test_capture_baseline_records_description_only_once(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["a"])
    test_tools.capture_baseline("nav1", "first desc")
    _set_screen(rt, ["b"])
    test_tools.capture_baseline("nav1", "different desc later")
    loaded = rt.baselines.load("nav1")
    assert loaded.description == "first desc"


def test_capture_baseline_refuses_empty_name(rt):
    from mainframe_mcp.tools import test_tools

    out = test_tools.capture_baseline("  ", "")
    assert out.startswith("REFUSED:")


# ── list_baselines ────────────────────────────────────────────────────────


def test_list_baselines_empty(rt):
    from mainframe_mcp.tools import test_tools

    out = test_tools.list_baselines()
    assert "no baselines" in out.lower()


def test_list_baselines_with_entries(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["x"])
    test_tools.capture_baseline("a", "")
    test_tools.capture_baseline("b", "")
    out = test_tools.list_baselines()
    assert "2 baseline(s)" in out
    assert "\na" in out and "\nb" in out


# ── run_test happy path ───────────────────────────────────────────────────


def test_run_test_pass_on_unchanged_replay(rt):
    """Capture a 2-frame baseline, then replay it against the SAME screens.
    Live session returns the same rows; result must be PASS.
    """
    from mainframe_mcp.tools import test_tools

    # Frame 1: starting screen
    _set_screen(rt, ["READY"])
    rt.last_action = FrameAction.none()
    test_tools.capture_baseline("flow", "")

    # Frame 2: after typing ISPF
    rt.last_action = FrameAction(kind="text", value="ISPF")
    _set_screen(rt, ["ISPF Primary"])
    test_tools.capture_baseline("flow")

    # Reset replay scaffolding — the live get_raw_screen will be called
    # twice in order: first for frame 1, then for frame 2. Cycle them.
    screens = iter(["READY\n" + "\n" * 23, "ISPF Primary\n" + "\n" * 23])
    rt.session.get_raw_screen.side_effect = lambda: next(screens)

    out = test_tools.run_test("flow")
    assert out.startswith("PASS:")
    # text action was replayed
    assert any(call.args == ("ISPF",) for call in rt.session.send_text.call_args_list)


def test_run_test_fail_when_screen_differs(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["READY"])
    rt.last_action = FrameAction.none()
    test_tools.capture_baseline("flow", "")

    rt.last_action = FrameAction(kind="aid", value="ENTER")
    _set_screen(rt, ["EXPECTED CONTENT"])
    test_tools.capture_baseline("flow")

    # Replay with a different second screen.
    screens = iter(["READY\n" + "\n" * 23, "DIFFERENT CONTENT\n" + "\n" * 23])
    rt.session.get_raw_screen.side_effect = lambda: next(screens)

    out = test_tools.run_test("flow")
    assert out.startswith("FAIL:")
    assert "frame 2" in out
    assert "row" in out


def test_run_test_missing_baseline(rt):
    from mainframe_mcp.tools import test_tools

    out = test_tools.run_test("does_not_exist")
    assert out.startswith("ERROR: baseline not found")


def test_run_test_empty_baseline(rt):
    from mainframe_mcp.tools import test_tools

    # Save an empty baseline directly.
    from mainframe_mcp.core.baselines import Baseline

    rt.baselines.save(Baseline(name="empty", description="", created=""))
    out = test_tools.run_test("empty")
    assert "no frames" in out


# ── compare_screens ──────────────────────────────────────────────────────


def test_compare_screens_pass_against_last_frame(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["only line"])
    test_tools.capture_baseline("c1", "")

    same = " 1| only line\n" + "\n".join(f"{i+1:2}| " for i in range(1, 24))
    out = test_tools.compare_screens(same, "c1")
    assert out.startswith("PASS:")


def test_compare_screens_fail_with_diff(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["expected"])
    test_tools.capture_baseline("c1", "")

    different = " 1| different\n" + "\n".join(f"{i+1:2}| " for i in range(1, 24))
    out = test_tools.compare_screens(different, "c1")
    assert out.startswith("FAIL:")
    assert "different" in out


def test_compare_screens_missing_baseline(rt):
    from mainframe_mcp.tools import test_tools

    out = test_tools.compare_screens(" 1| x", "nope")
    assert out.startswith("ERROR: baseline not found")


def test_compare_screens_empty_actual_refused(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["x"])
    test_tools.capture_baseline("c1", "")
    out = test_tools.compare_screens("   ", "c1")
    assert out.startswith("REFUSED:")


# ── delete_baseline (two-call CONFIRM) ────────────────────────────────────


def _token_from(text: str) -> str | None:
    m = re.search(r"token: (\S+)", text)
    return m.group(1) if m else None


def test_delete_baseline_first_call_issues_token(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["x"])
    test_tools.capture_baseline("victim", "")
    out = test_tools.delete_baseline("victim", "none")
    assert out.startswith("CONFIRM:")
    assert _token_from(out) is not None
    assert rt.baselines.exists("victim")  # NOT deleted yet


def test_delete_baseline_second_call_applies(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["x"])
    test_tools.capture_baseline("victim", "")
    first = test_tools.delete_baseline("victim", "none")
    token = _token_from(first)
    second = test_tools.delete_baseline("victim", token)
    assert second.startswith("OK: deleted baseline victim")
    assert not rt.baselines.exists("victim")


def test_delete_baseline_token_mismatch_issues_new(rt):
    from mainframe_mcp.tools import test_tools

    _set_screen(rt, ["x"])
    test_tools.capture_baseline("a", "")
    test_tools.capture_baseline("b", "")
    first = test_tools.delete_baseline("a", "none")
    token = _token_from(first)
    # Try to use a's token to delete b — must be refused with a new CONFIRM.
    out = test_tools.delete_baseline("b", token)
    assert out.startswith("CONFIRM:")
    assert rt.baselines.exists("a") and rt.baselines.exists("b")


def test_delete_baseline_missing(rt):
    from mainframe_mcp.tools import test_tools

    out = test_tools.delete_baseline("nope", "x")
    assert out.startswith("ERROR: baseline not found")
