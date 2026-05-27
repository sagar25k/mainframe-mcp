from __future__ import annotations

import pytest

from mainframe_mcp.safety.abend import detect_abend
from mainframe_mcp.safety.abend_state import AbendLockoutState


@pytest.mark.parametrize(
    "text,expected",
    [
        # Exact-code matches.
        ("JOB FAILED WITH S0C7 AT OFFSET", "S0C7"),
        ("user abend U4038 in step LKED", "U4038"),
        ("CICS ASRA transaction abended", "ASRA"),
        ("DFHAC2206 hello world", "DFHAC2206"),
        ("generic Sabc code", "SABC"),
        # Clean output.
        ("clean output, return code 0000", None),
        # Bare-word ABEND/ABENDED now requires structural context.
        ("JOB FAILED ABEND", "ABEND"),
        ("STEP1 ABENDED", "ABEND"),
        ("IEF450I JOB1 STEP1 ABEND", "ABEND"),
        ("IEF472I COMPLETION CODE ABEND", "ABEND"),
    ],
)
def test_detect_abend_table(text, expected):
    got = detect_abend(text)
    if expected is None:
        assert got is None
    else:
        assert got == expected


# ── False-positive guards (Phase 4 hardening) ─────────────────────────────
#
# Real-world examples of the word "ABEND" appearing in screen text WITHOUT
# being a real abend. detect_abend must not trip on any of these.


@pytest.mark.parametrize(
    "text,reason",
    [
        # The Phase 4 live-verify smoking gun: ADCD's JES2 rejected a job
        # whose JOB-card jobname was literally "ABEND", and the IKJ56328I
        # rejection message echoed the jobname in scrollback. The plugin
        # falsely tripped the abend lockout on the word.
        (
            "IKJ56328I JOB ABEND REJECTED - JOBNAME MUST START WITH YOUR USERID",
            "job name happens to be ABEND",
        ),
        # A help text or docstring snippet would freeze the plugin too.
        (
            "Type 'help abend' for diagnostic guidance. Hit ENTER to continue.",
            "help mention of abend",
        ),
        # A PDS member named ABEND showing up in a 3.4 listing.
        (
            "ADCDC.MCPTEST.SOURCE\n  ABEND\n  HELLO\n  SLOW",
            "PDS member listing",
        ),
        # An audit log row referencing a tool that had 'abend' in its
        # description field.
        (
            "audit row 42: tool=fetch_sysout outcome=ok desc='check for abend'",
            "audit log description",
        ),
        # The word inside a longer English narrative with no structural
        # marker should not trip.
        (
            "We should test what happens when an abend occurs during a run.",
            "narrative english",
        ),
    ],
)
def test_detect_abend_no_false_positive_on_bare_word(text, reason):
    got = detect_abend(text)
    assert got is None, f"false positive: detect_abend should return None for: {reason!r}"


def test_detect_abend_real_code_still_trips_when_word_appears():
    """If a real S/U code is present alongside the word, the code wins."""
    text = (
        "IEF450I JOB ADCDC1 STEP1 ABEND S806\n"
        "  PROGRAM NAME NOT FOUND\n"
    )
    assert detect_abend(text) == "S806"


def test_detect_abend_word_with_real_context_still_trips():
    """Bare word PLUS a structural context marker MUST still trip — the
    hardening tightens the bare-word path, it doesn't remove it."""
    # "JOB FAILED" is one of the context markers.
    assert detect_abend("JOB FAILED ABEND - no further details") == "ABEND"
    # IEF450I id alone signals a real abend message.
    assert detect_abend("IEF450I JOB STEP1 abend") == "ABEND"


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
