"""Abend detection on screen text.

Detection strategy (three layers, tried in order):

  1. Exact-code match against a known-abend allow-list (S0C7, U4038,
     CICS letter codes like ASRA, DFHAC2206, …). These map 1:1 to
     specific failure modes.
  2. Generic Sxxx / Uxxxx regex (word-bounded). Catches any z/OS
     system or user abend code not in the allow-list.
  3. Bare-word "ABEND" ONLY when accompanied by a structural marker
     that proves it's a real failure narrative — not the word
     appearing in help text, a member name, a JES rejection message
     about a job named ABEND, etc.

Layer 3 is the safety hardening from the Phase 4 live verify, where
the literal word "ABEND" in screen scrollback (from the IKJ56328I
rejection of a job whose jobname happened to be "ABEND") would
falsely trip the abend lockout. False trips freeze legitimate work
just as badly as missed trips — so the bare-word path now requires
co-occurrence with a real abend narrative marker.
"""
from __future__ import annotations

import re

KNOWN_ABENDS: tuple[str, ...] = (
    "S0C1", "S0C4", "S0C7", "S322", "S806", "S813", "S913",
    "U4038",
    "ASRA", "AICA", "AEY7", "APCT", "ASRB", "AEXL",
    "DFHAC2206",
)

_GENERIC = re.compile(r"\b(S[0-9A-F]{3}|U\d{4})\b")
_ABEND_WORD = re.compile(r"\bABEND(?:ED)?\b", re.IGNORECASE)

# Phrases that indicate a bare-word "ABEND" appears in a true failure
# context, not in unrelated screen text. Match against the uppercased
# screen body. All are taken from real JES2 / TSO / CICS messages.
_ABEND_CONTEXT_MARKERS: tuple[str, ...] = (
    "JOB FAILED",
    "STEP ABENDED",
    "STEP WAS ABENDED",
    "ABENDED",                # IEF450I "JOB jobname STEP ... ABENDED ..."
    "COMPLETION CODE",        # IEF142I "STEP - COMPLETION CODE Sxxx"
    "COMP CODE",              # variant emitted by some z/OS releases
    "USER ABEND",             # explicit user-abend narrative
    "SYSTEM ABEND",
    "ABEND CODE",
    "DUMP TAKEN",             # SVC dump message accompanies real abends
    "IEF450I",                # JOB FAILED message id
    "IEF472I",                # JOB FAILED with abend code
)


def detect_abend(screen_text: str | bytes) -> str | None:
    if isinstance(screen_text, bytes):
        text = screen_text.decode("utf-8", errors="replace")
    else:
        text = screen_text

    upper = text.upper()
    for code in KNOWN_ABENDS:
        if code in upper:
            return code

    m = _GENERIC.search(upper)
    if m:
        return m.group(1)

    # Bare-word "ABEND" — only trip when a real abend narrative is
    # nearby. Without this guard, any text containing the word "ABEND"
    # (a help mention, a member name, a JES rejection of a job named
    # ABEND, an audit log snippet) would falsely freeze the plugin.
    if _ABEND_WORD.search(text):
        if any(marker in upper for marker in _ABEND_CONTEXT_MARKERS):
            return "ABEND"
    return None
