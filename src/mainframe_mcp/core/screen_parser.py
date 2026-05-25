"""Screen formatting + known-screen signature detection."""
from __future__ import annotations

from dataclasses import dataclass

SCREEN_COLS = 80
SCREEN_ROWS = 24


def normalize_screen(raw: str | bytes) -> list[str]:
    """Coerce raw screen bytes/string to 24 padded rows of width 80."""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = raw
    text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    lines = text.split("\n") if text else []

    # If we got something other than 24 lines (e.g. wrapping), reflow on 80-col boundaries.
    if len(lines) != SCREEN_ROWS and len("".join(lines)) >= SCREEN_COLS:
        flat = "".join(line.ljust(SCREEN_COLS)[:SCREEN_COLS] for line in lines)
        lines = [flat[i : i + SCREEN_COLS] for i in range(0, len(flat), SCREEN_COLS)]

    rows = [(lines[i] if i < len(lines) else "").ljust(SCREEN_COLS)[:SCREEN_COLS] for i in range(SCREEN_ROWS)]
    return rows


def format_screen(raw: str | bytes) -> str:
    """Row-numbered format `{i+1:2}| {line}` (hack3270-compatible)."""
    rows = normalize_screen(raw)
    return "\n".join(f"{i+1:2}| {row}" for i, row in enumerate(rows))


def find_text(raw: str | bytes, pattern: str) -> list[tuple[int, int]]:
    """Return list of (row_1based, col_1based) where pattern appears."""
    if not pattern:
        return []
    rows = normalize_screen(raw)
    hits: list[tuple[int, int]] = []
    for r, line in enumerate(rows, start=1):
        start = 0
        while True:
            idx = line.find(pattern, start)
            if idx < 0:
                break
            hits.append((r, idx + 1))
            start = idx + 1
    return hits


def get_text_at(raw: str | bytes, row: int, col: int, length: int = 80) -> str:
    rows = normalize_screen(raw)
    if not 1 <= row <= SCREEN_ROWS:
        return ""
    line = rows[row - 1]
    start = max(0, col - 1)
    return line[start : start + length]


@dataclass(slots=True, frozen=True)
class ScreenSignature:
    screen_id: str
    text: str
    row: int | None = None  # 1-based row; None means "search any row"


SIGNATURES: tuple[ScreenSignature, ...] = (
    ScreenSignature("ISPF_DSLIST", "Data Set List Utility"),
    ScreenSignature("ISPF_DSLIST", "DSLIST"),
    ScreenSignature("ISPF_PRIMARY", "ISPF Primary Option Menu"),
    ScreenSignature("ISPF_EDIT", "EDIT"),
    ScreenSignature("ISPF_BROWSE", "BROWSE"),
    ScreenSignature("SDSF_HOME", "Display  Filter  View  Print  Options"),
    ScreenSignature("VTAM_LOGO", "Application Developer System"),
    ScreenSignature("TSO_LOGON_PANEL", "TSO/E LOGON"),
    ScreenSignature("TSO_READY", "READY"),  # last — most generic
)


def identify_screen(raw: str | bytes) -> str:
    rows = normalize_screen(raw)
    for sig in SIGNATURES:
        if sig.row is not None:
            if 1 <= sig.row <= SCREEN_ROWS and sig.text in rows[sig.row - 1]:
                return sig.screen_id
        else:
            if sig.screen_id == "TSO_READY":
                # Tighter: READY must be its own line, not part of "ALREADY".
                if any(line.strip() == "READY" for line in rows):
                    return sig.screen_id
            elif any(sig.text in line for line in rows):
                return sig.screen_id
    return "UNKNOWN"
