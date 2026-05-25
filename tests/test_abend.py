from __future__ import annotations

import pytest

from mainframe_mcp.safety.abend import detect_abend
from mainframe_mcp.safety.abend_state import AbendLockoutState


@pytest.mark.parametrize(
    "text,expected",
    [
        ("JOB FAILED WITH S0C7 AT OFFSET", "S0C7"),
        ("user abend U4038 in step LKED", "U4038"),
        ("CICS ASRA transaction abended", "ASRA"),
        ("ABEND occurred during execution", "ABEND"),
        ("clean output, return code 0000", None),
        ("DFHAC2206 hello world", "DFHAC2206"),
        ("generic Sabc code", "SABC"),
    ],
)
def test_detect_abend_table(text, expected):
    got = detect_abend(text)
    if expected is None:
        assert got is None
    else:
        assert got == expected


def test_lockout_lifecycle():
    s = AbendLockoutState(3)
    assert s.consume() == (False, None)
    s.trip("S0C7")
    assert s.consume() == (True, "S0C7")
    assert s.remaining == 2
    s.consume()
    s.consume()
    assert s.consume() == (False, None)


def test_lockout_clear():
    s = AbendLockoutState(2)
    s.trip("ASRA")
    s.clear()
    assert s.consume() == (False, None)
