"""Unit tests for the ISPF 3.4 entry-panel flavor fork.

The Phase 2 read path was originally written against IBM ISPF/PDF as
shipped with ADCD z/OS 1.10. TK5's MVS 3.8j ships Rocket RFE instead,
which titles the same panel differently and uses an arrow marker
instead of dot-leader for field separators. These tests pin both
flavors so a future ISPF distribution that breaks one doesn't silently
break the other.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core.ispf_dataset import (
    IspfDatasetAdapter,
    _DSLIST_FIELD_LABELS,
    _DSLIST_TITLE_MARKERS,
)
from mainframe_mcp.core.screen_parser import normalize_screen


FIX_DIR = Path(__file__).parent / "fixtures" / "screens"


def _load(name: str) -> str:
    return (FIX_DIR / name).read_text(encoding="utf-8")


# ── helpers ────────────────────────────────────────────────────────────────


def test_dslist_title_markers_contains_both_flavors():
    assert "Data Set List Utility" in _DSLIST_TITLE_MARKERS  # IBM PDF
    assert "RFE DSLIST" in _DSLIST_TITLE_MARKERS             # TK5 / Rocket RFE


def test_dslist_field_labels_contains_both_flavors():
    assert "Dsname Level" in _DSLIST_FIELD_LABELS             # IBM PDF
    assert "Data set name prefix" in _DSLIST_FIELD_LABELS     # RFE


# ── field-input column resolver ────────────────────────────────────────────


def test_field_input_col_dot_leader():
    """IBM PDF: `Dsname Level . . . <input>` — input starts after the leader."""
    line = "   Dsname Level . . . ADCDC.*"
    after = line.index("Dsname Level") + len("Dsname Level")
    col = IspfDatasetAdapter._field_input_col(line, after)
    # 1-based col where 'A' of ADCDC.* sits.
    assert line[col - 1] == "A"


def test_field_input_col_arrow_marker():
    """RFE: `Data set name prefix ==>  <input>` — input starts after `==> `."""
    line = "      Data set name prefix ==>  SYS2.PROCLIB"
    after = line.index("Data set name prefix") + len("Data set name prefix")
    col = IspfDatasetAdapter._field_input_col(line, after)
    assert line[col - 1] == "S"


def test_field_input_col_triple_arrow():
    """Command-line style `===>` (used by IBM PDF Option line)."""
    line = " Option ===> 3.4"
    after = line.index("Option") + len("Option")
    col = IspfDatasetAdapter._field_input_col(line, after)
    assert line[col - 1] == "3"


def test_field_input_col_plain_whitespace_fallback():
    """No dot leader, no arrow — fall through to skipping spaces."""
    line = " Label    payload"
    after = line.index("Label") + len("Label")
    col = IspfDatasetAdapter._field_input_col(line, after)
    assert line[col - 1] == "p"


# ── _fill_3_4_dsname_level with mocked client (both flavors) ───────────────


def _make_adapter_with_fake_client(rows: list[str]):
    cfg = Config()
    session = MagicMock()
    session.get_raw_screen.return_value = "\n".join(rows)
    session._client = MagicMock()
    return IspfDatasetAdapter(session, cfg), session._client


def test_fill_3_4_uses_dot_leader_for_ibm_pdf():
    rows = normalize_screen(_load("dslist_entry_adcd.txt"))
    adapter, client = _make_adapter_with_fake_client(rows)
    adapter._fill_3_4_dsname_level("ADCDC.*")

    # moveTo was called on the row containing "Dsname Level".
    args = client.moveTo.call_args
    row, col = args.args
    assert "Dsname Level" in rows[row - 1]
    # Resulting cursor lands where the existing value 'ADCDC.*' is in fixture.
    assert rows[row - 1][col - 1] == "A"
    client.delField.assert_called_once()
    client.sendText.assert_called_once_with("ADCDC.*")


def test_fill_3_4_uses_arrow_marker_for_tk5_rfe():
    rows = normalize_screen(_load("dslist_entry_tk5.txt"))
    adapter, client = _make_adapter_with_fake_client(rows)
    adapter._fill_3_4_dsname_level("HERC01.MCPTEST")

    args = client.moveTo.call_args
    row, col = args.args
    assert "Data set name prefix" in rows[row - 1]
    # On the empty fixture field the cursor lands at the first space after
    # `==> `; that column must be PAST the `>` and PAST one trailing space.
    line = rows[row - 1]
    arrow_end = line.index("==>") + 3
    assert col >= arrow_end + 1
    client.delField.assert_called_once()
    client.sendText.assert_called_once_with("HERC01.MCPTEST")


def test_fill_3_4_raises_when_neither_label_found():
    """Unknown ISPF flavor: error message names the labels searched so a
    future maintainer knows what to look for.
    """
    rows = ["   no relevant labels here   ", "   another empty line   "]
    adapter, _ = _make_adapter_with_fake_client(rows)
    with pytest.raises(RuntimeError, match="searched labels"):
        adapter._fill_3_4_dsname_level("X")


# ── title-detection error path ─────────────────────────────────────────────


def test_wait_for_dslist_panel_error_message_lists_titles_searched():
    """If neither title shows up within timeout, the raised error must list
    the candidate strings so future host variants are easy to add.
    """
    cfg = Config()
    session = MagicMock()
    session.get_raw_screen.return_value = "completely unrelated screen content"
    session._client = MagicMock()
    adapter = IspfDatasetAdapter(session, cfg)

    with pytest.raises(RuntimeError, match="searched titles"):
        adapter._wait_for_dslist_entry_panel(timeout=0.1)
