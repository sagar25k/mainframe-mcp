"""Abend detection on screen text."""
from __future__ import annotations

import re

KNOWN_ABENDS: tuple[str, ...] = (
    "S0C1", "S0C4", "S0C7", "S322", "S806", "S813", "S913",
    "U4038",
    "ASRA", "AICA", "AEY7", "APCT", "ASRB", "AEXL",
    "DFHAC2206",
)

_GENERIC = re.compile(r"\b(S[0-9A-F]{3}|U\d{4})\b")
_ABEND_WORD = re.compile(r"\bABEND\b", re.IGNORECASE)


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

    if _ABEND_WORD.search(text):
        return "ABEND"
    return None
