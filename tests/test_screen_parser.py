from __future__ import annotations

from pathlib import Path

from mainframe_mcp.core.screen_parser import (
    find_text,
    format_screen,
    get_text_at,
    identify_screen,
    normalize_screen,
)


def _load(fix_dir: Path, name: str) -> str:
    return (fix_dir / name).read_text(encoding="utf-8")


def test_normalize_pads_to_24x80(screens_dir):
    rows = normalize_screen(_load(screens_dir, "tso_ready.txt"))
    assert len(rows) == 24
    assert all(len(r) == 80 for r in rows)


def test_format_screen_numbered(screens_dir):
    out = format_screen(_load(screens_dir, "ispf_primary.txt"))
    lines = out.splitlines()
    assert lines[0].startswith(" 1| ")
    assert lines[23].startswith("24| ")


def test_find_text_returns_positions(screens_dir):
    raw = _load(screens_dir, "ispf_primary.txt")
    hits = find_text(raw, "Option ===>")
    assert hits == [(2, 2)]


def test_find_text_none_when_absent(screens_dir):
    raw = _load(screens_dir, "ispf_primary.txt")
    assert find_text(raw, "ZZZNOMATCH") == []


def test_get_text_at_extracts_slice(screens_dir):
    raw = _load(screens_dir, "ispf_primary.txt")
    text = get_text_at(raw, 1, 27, 24)
    assert "ISPF Primary Option Menu" in text


def test_identify_tso(screens_dir):
    assert identify_screen(_load(screens_dir, "tso_ready.txt")) == "TSO_READY"


def test_identify_ispf(screens_dir):
    assert identify_screen(_load(screens_dir, "ispf_primary.txt")) == "ISPF_PRIMARY"


def test_identify_unknown():
    assert identify_screen("nothing useful here") == "UNKNOWN"
