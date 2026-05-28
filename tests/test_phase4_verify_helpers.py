"""Unit tests for scripts/phase4_verify.py pure helpers.

Covers the run-unique PDS naming and the RC-verified-cleanup predicate
introduced to fix the cross-run bootstrap residue (README §14.9). Host
I/O is not exercised here — only the deterministic, mockable logic.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

# scripts/ is not an installed package; put the project root on the path
# so `import scripts.phase4_verify` resolves regardless of pytest's CWD.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.phase4_verify import (  # noqa: E402
    make_run_pds_name,
    pds_deletion_confirmed,
)


# ── make_run_pds_name ──────────────────────────────────────────────────────


def test_run_pds_name_format():
    name = make_run_pds_name("ADCDC", when=0)
    # <hlq>.MCPTEST.J<HHMMSS>
    assert re.fullmatch(r"ADCDC\.MCPTEST\.J\d{6}", name), name


def test_run_pds_name_uppercases_hlq():
    assert make_run_pds_name("adcdc", when=0).startswith("ADCDC.")


def test_run_pds_name_blank_userid_falls_back_to_adcdc():
    assert make_run_pds_name("", when=0).startswith("ADCDC.")
    assert make_run_pds_name("   ", when=0).startswith("ADCDC.")


def test_run_pds_name_last_qualifier_is_valid_length():
    # The J<HHMMSS> qualifier must be <= 8 chars and start with a letter.
    last = make_run_pds_name("ADCDC", when=0).split(".")[-1]
    assert last[0].isalpha()
    assert 1 <= len(last) <= 8


def test_run_pds_name_differs_across_seconds():
    a = make_run_pds_name("ADCDC", when=0)
    b = make_run_pds_name("ADCDC", when=61)  # +1 min 1 s → different HHMMSS
    assert a != b


def test_run_pds_name_custom_hlq_passthrough():
    # A different userid produces a different HLQ.
    assert make_run_pds_name("ADCDB", when=0).startswith("ADCDB.MCPTEST.J")


# ── pds_deletion_confirmed ──────────────────────────────────────────────────


def test_deletion_confirmed_when_probe_reports_error():
    probe = lambda pds: "ERROR: dataset not found: ADCDC.MCPTEST.J010101"
    assert pds_deletion_confirmed(probe, "ADCDC.MCPTEST.J010101") is True


def test_deletion_not_confirmed_when_dataset_still_present():
    probe = lambda pds: "DSORG=PO RECFM=FB LRECL=80 ..."
    assert pds_deletion_confirmed(probe, "ADCDC.MCPTEST.J010101") is False


def test_deletion_confirmed_passes_exact_pds_to_probe():
    seen = {}

    def probe(pds):
        seen["pds"] = pds
        return "ERROR: not in catalog"

    pds_deletion_confirmed(probe, "ADCDC.MCPTEST.J123456")
    assert seen["pds"] == "ADCDC.MCPTEST.J123456"


def test_deletion_not_confirmed_on_empty_probe_result():
    # An empty probe result is NOT an ERROR string → treated as "still
    # present" (conservative: never falsely claim deletion succeeded).
    assert pds_deletion_confirmed(lambda pds: "", "X") is False
