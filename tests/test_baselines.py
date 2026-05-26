"""Tests for the baseline YAML store + frame/diff helpers."""
from __future__ import annotations

from pathlib import Path

import pytest

from mainframe_mcp.core.baselines import (
    Baseline,
    BaselineStore,
    Frame,
    FrameAction,
    diff_screens,
    format_screen_diff,
    safe_baseline_filename,
)


# ── safe_baseline_filename ────────────────────────────────────────────────


def test_safe_baseline_filename_passes_clean_names():
    assert safe_baseline_filename("ispf_nav") == "ispf_nav"
    assert safe_baseline_filename("flow-3.4") == "flow-3.4"


def test_safe_baseline_filename_replaces_unsafe_chars():
    assert safe_baseline_filename("a b/c\\d?") == "a_b_c_d_"


def test_safe_baseline_filename_rejects_empty():
    with pytest.raises(ValueError, match="at least one safe"):
        safe_baseline_filename("")


# ── FrameAction (de)serialisation ─────────────────────────────────────────


def test_frame_action_none_factory():
    a = FrameAction.none()
    assert a.kind == "none"
    assert a.value == ""


def test_frame_action_roundtrip_aid():
    a = FrameAction(kind="aid", value="PF3")
    assert FrameAction.from_dict(a.to_dict()) == a


def test_frame_action_roundtrip_text():
    a = FrameAction(kind="text", value="ISPF")
    assert FrameAction.from_dict(a.to_dict()) == a


def test_frame_action_from_dict_defaults_to_none():
    a = FrameAction.from_dict({})
    assert a.kind == "none"
    assert a.value == ""


# ── Baseline YAML roundtrip ───────────────────────────────────────────────


def _sample_baseline() -> Baseline:
    b = Baseline(name="t1", description="ispf flow", created="2026-05-25T12:00:00+00:00")
    b.append(FrameAction.none(), [" 1| READY"])
    b.append(FrameAction(kind="text", value="ISPF"), [" 1| ISPF Primary"])
    b.append(FrameAction(kind="aid", value="ENTER"), [" 1| panel"])
    return b


def test_baseline_yaml_roundtrip_preserves_frames():
    src = _sample_baseline()
    text = src.to_yaml()
    parsed = Baseline.from_yaml(text)
    assert parsed.name == src.name
    assert parsed.description == src.description
    assert len(parsed.frames) == len(src.frames)
    for a, b in zip(src.frames, parsed.frames):
        assert a.action == b.action
        assert a.screen == b.screen


def test_baseline_from_empty_yaml_has_no_frames():
    b = Baseline.from_yaml("")
    assert b.name == ""
    assert b.frames == []


# ── BaselineStore CRUD ───────────────────────────────────────────────────


@pytest.fixture
def store(tmp_path) -> BaselineStore:
    return BaselineStore(tmp_path / "baselines")


def test_store_save_load_roundtrip(store):
    b = _sample_baseline()
    store.save(b)
    loaded = store.load("t1")
    assert loaded is not None
    assert len(loaded.frames) == 3
    assert loaded.frames[0].action.kind == "none"
    assert loaded.frames[1].action.value == "ISPF"


def test_store_load_missing_returns_none(store):
    assert store.load("nope") is None


def test_store_exists(store):
    assert store.exists("x") is False
    store.save(Baseline(name="x", description="", created=""))
    assert store.exists("x") is True


def test_store_list_returns_sorted_names(store):
    store.save(Baseline(name="z", description="", created=""))
    store.save(Baseline(name="a", description="", created=""))
    store.save(Baseline(name="m", description="", created=""))
    assert store.list() == ["a", "m", "z"]


def test_store_list_empty_when_dir_missing(tmp_path):
    s = BaselineStore(tmp_path / "missing")
    assert s.list() == []


def test_store_delete_returns_true_when_present(store):
    store.save(Baseline(name="d", description="", created=""))
    assert store.delete("d") is True
    assert store.exists("d") is False


def test_store_delete_returns_false_when_absent(store):
    assert store.delete("never") is False


def test_store_save_sanitises_filename(store):
    store.save(Baseline(name="weird name?", description="", created=""))
    # Saved as weird_name_.yaml
    paths = list(store.root().glob("*.yaml"))
    assert len(paths) == 1
    assert paths[0].name == "weird_name_.yaml"


# ── screen diff helpers ───────────────────────────────────────────────────


def test_diff_screens_empty_when_equal():
    a = [" 1| hello ", " 2| world"]
    assert diff_screens(a, a) == []


def test_diff_screens_ignores_trailing_whitespace():
    a = [" 1| hello", " 2| world"]
    b = [" 1| hello   ", " 2| world"]
    assert diff_screens(a, b) == []


def test_diff_screens_reports_row_with_change():
    a = [" 1| hello", " 2| world"]
    b = [" 1| hello", " 2| WORLD"]
    diffs = diff_screens(a, b)
    assert len(diffs) == 1
    row, exp, act = diffs[0]
    assert row == 2
    assert exp.endswith("world")
    assert act.endswith("WORLD")


def test_diff_screens_handles_length_mismatch():
    a = [" 1| only", " 2| two"]
    b = [" 1| only"]
    diffs = diff_screens(a, b)
    assert len(diffs) == 1
    assert diffs[0][0] == 2


def test_format_screen_diff_includes_expected_and_actual():
    diffs = [(5, "expected here", "actual there")]
    out = format_screen_diff(diffs)
    assert "row 5" in out
    assert "expected here" in out
    assert "actual there" in out
