"""Screen-reading tools (read-only)."""
from __future__ import annotations

from ..core.screen_parser import (
    format_screen,
    find_text as _find_text,
    get_text_at as _get_text_at,
    identify_screen as _identify_screen,
    normalize_screen,
)
from ..runtime import get_runtime, tool_wrapper
from ..safety.abend import detect_abend


@tool_wrapper("get_screen")
def get_screen() -> str:
    """Return the current 3270 screen, row-numbered (24 rows x 80 cols)."""
    rt = get_runtime()
    return rt.session.get_formatted_screen()


@tool_wrapper("find_text", arg_keys=("pattern",))
def find_text(pattern: str) -> str:
    """Return all (row, col) coordinates where the literal pattern appears on the current screen.

    Args:
        pattern: Exact text to search for. Case-sensitive.
    """
    rt = get_runtime()
    raw = rt.session.get_raw_screen()
    hits = _find_text(raw, pattern)
    if not hits:
        return f"no matches for {pattern!r}"
    lines = [f"{len(hits)} match(es) for {pattern!r}:"]
    for r, c in hits:
        lines.append(f"  row={r:2} col={c:2}")
    return "\n".join(lines)


@tool_wrapper("get_text_at", arg_keys=("row", "col", "length"))
def get_text_at(row: int, col: int, length: int = 80) -> str:
    """Return text at a specific screen position.

    Args:
        row: 1-based row index (1-24).
        col: 1-based column index (1-80).
        length: Number of characters to read.
    """
    rt = get_runtime()
    raw = rt.session.get_raw_screen()
    text = _get_text_at(raw, row, col, length)
    return f"row={row} col={col} len={length}: {text!r}"


@tool_wrapper("analyze_screen_fields")
def analyze_screen_fields() -> str:
    """Return a per-row inventory of non-blank content on the current screen.

    Heuristic only: returns each non-empty stripped line with its row number so the AI can
    locate input fields by neighboring labels.
    """
    rt = get_runtime()
    rows = normalize_screen(rt.session.get_raw_screen())
    lines: list[str] = []
    for i, line in enumerate(rows, start=1):
        stripped = line.rstrip()
        if stripped.strip():
            lines.append(f"{i:2}| {stripped}")
    if not lines:
        return "(screen empty)"
    return "\n".join(lines)


@tool_wrapper("identify_screen")
def identify_screen() -> str:
    """Identify the current screen against known signatures.

    Returns a screen_id like TSO_READY, ISPF_PRIMARY, ISPF_DSLIST, ISPF_EDIT, SDSF_HOME, or UNKNOWN.
    """
    rt = get_runtime()
    raw = rt.session.get_raw_screen()
    sid = _identify_screen(raw)
    return f"screen_id={sid}"


@tool_wrapper("check_for_errors")
def check_for_errors() -> str:
    """Scan the current screen for abend codes or error markers. Trips lockout if abend found."""
    rt = get_runtime()
    raw = rt.session.get_raw_screen()
    code = detect_abend(raw)
    if code:
        rt.abend_state.trip(code)
        return (
            f"ABEND DETECTED: {code}\n"
            f"Lockout active for next {rt.cfg.safety.abend_lockout_calls} call(s).\n"
            f"Investigate before continuing.\n\n"
            f"{format_screen(raw)}"
        )
    return "no abend detected"
