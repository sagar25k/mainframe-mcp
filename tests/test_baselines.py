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


# ── ignore_patterns: regex masking before diff ────────────────────────────


def test_diff_screens_masks_simple_pattern():
    """Time-of-day field differs between runs but is masked out."""
    a = [" 1| Banner TIME 12:34:56 today"]
    b = [" 1| Banner TIME 09:01:22 today"]
    assert diff_screens(a, b, ignore_patterns=[r"TIME \d{2}:\d{2}:\d{2}"]) == []


def test_diff_screens_masks_multiple_patterns():
    a = [" 1| TERM=LCL703 DATE 2026/05/27"]
    b = [" 1| TERM=LCL999 DATE 2026/06/01"]
    out = diff_screens(
        a, b,
        ignore_patterns=[r"TERM=LCL\d{3}", r"DATE \d{4}/\d{2}/\d{2}"],
    )
    assert out == []


def test_diff_screens_does_not_mask_outside_pattern():
    """A pattern only masks its own match; other text still diffs."""
    a = [" 1| TIME 12:34:56 status=OK"]
    b = [" 1| TIME 09:01:22 status=FAIL"]
    diffs = diff_screens(a, b, ignore_patterns=[r"TIME \d{2}:\d{2}:\d{2}"])
    assert len(diffs) == 1
    assert diffs[0][0] == 1
    # Returned tuple holds the ORIGINAL row text, not the masked form.
    assert "status=OK" in diffs[0][1]
    assert "status=FAIL" in diffs[0][2]


def test_diff_screens_ignores_invalid_regex_silently():
    """A bad pattern is skipped — it must not raise and must not take
    the entire diff offline."""
    a = [" 1| ALPHA"]
    b = [" 1| BETA"]
    diffs = diff_screens(a, b, ignore_patterns=["[unclosed", r"\b\w+\b"])
    # The valid pattern \b\w+\b masks every word → both rows mask to spaces.
    assert diffs == []


def test_diff_screens_empty_ignore_patterns_is_identity():
    a = [" 1| HI"]
    b = [" 1| BYE"]
    no_ignore = diff_screens(a, b)
    with_empty = diff_screens(a, b, ignore_patterns=[])
    with_none = diff_screens(a, b, ignore_patterns=None)
    assert no_ignore == with_empty == with_none


def test_baseline_ignore_patterns_roundtrip_yaml():
    b = Baseline(name="t", description="", created="", ignore_patterns=[r"\d+"])
    b.append(FrameAction.none(), [" 1| 12345"])
    text = b.to_yaml()
    parsed = Baseline.from_yaml(text)
    assert parsed.ignore_patterns == [r"\d+"]


def test_baseline_yaml_without_ignore_patterns_decodes_to_empty_list():
    """Older baselines (pre-Phase-5-hardening) have no ignore_patterns
    key; they must load with an empty list, not raise."""
    yaml_text = (
        "name: legacy\n"
        "description: ''\n"
        "created: ''\n"
        "frames: []\n"
    )
    b = Baseline.from_yaml(yaml_text)
    assert b.ignore_patterns == []


def test_baseline_add_ignore_patterns_dedupes():
    b = Baseline(name="t", description="", created="")
    added1 = b.add_ignore_patterns(["A", "B"])
    added2 = b.add_ignore_patterns(["A", "C"])
    assert added1 == 2
    assert added2 == 1  # only C is new
    assert b.ignore_patterns == ["A", "B", "C"]


def test_baseline_add_ignore_patterns_strips_and_skips_empty():
    b = Baseline(name="t", description="", created="")
    b.add_ignore_patterns(["  spaced  ", "", "   "])
    assert b.ignore_patterns == ["spaced"]


# ── corruption / missing-file resilience ──────────────────────────────────


def test_baseline_from_malformed_yaml_returns_empty_baseline():
    """A corrupt YAML file should not crash the loader — return a
    fresh empty Baseline so callers see 'no frames' and surface a
    clean error rather than an unhandled exception."""
    # PyYAML parses scalar/string yaml as the literal string, not a dict.
    # from_yaml handles that path by returning empty Baseline.
    b = Baseline.from_yaml("just a string with no structure")
    assert b.frames == []
    assert b.ignore_patterns == []


def test_store_load_corrupt_file_raises_yaml_error(store, tmp_path):
    """A truly corrupt YAML file (syntax error) raises — caller must
    handle it. This documents the contract rather than asserting silent
    recovery (which would hide real corruption)."""
    import yaml as _yaml
    path = store._path("broken")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("- this : is : not : valid : yaml : :", encoding="utf-8")
    with pytest.raises(_yaml.YAMLError):
        store.load("broken")
