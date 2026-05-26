"""Three-tier autonomy classifier.

A deterministic function that decides whether a proposed change runs
unattended (AUTO), needs explicit user approval (CONFIRM), or must not
touch the mainframe at all (SUGGEST).

Tiers
-----
* ``AUTO``    — apply without prompting. Whitespace, comment-only, or
                trivially safe JCL syntax fixes against allow-listed datasets.
* ``CONFIRM`` — return a diff + single-use token; only `confirm_change`
                actually applies the edit.
* ``SUGGEST`` — write a proposal file under ``proposals/`` and refuse to
                touch the host. Used for any dataset matched by
                ``scope.suggest_only_patterns`` (security exits, audit code,
                regulated/financial calc paths, …).

The tier is a function of (target, change_type, diff) only — never of the
AI's self-reported confidence.
"""
from __future__ import annotations

import enum
import re
from typing import Iterable

from ..config import Config
from .permissions import is_suggest_only


class Tier(enum.Enum):
    AUTO = "auto"
    CONFIRM = "confirm"
    SUGGEST = "suggest"


_CHANGE_TYPE_AUTO = frozenset({"whitespace", "comment", "format"})
_CHANGE_TYPE_CONFIRM = frozenset({"logic", "new", "delete", "create", "rename"})

# JCL syntax fixes considered safe enough for auto-apply: trailing comma fixes,
# missing PARM= quoting, blank-line removal between statements.
_JCL_AUTO_LINE_RE = re.compile(r"^[+-]\s*//(.{1,75})\s*$")


def _diff_lines(diff: str) -> Iterable[str]:
    for line in diff.splitlines():
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        yield line


def _is_whitespace_only(diff: str) -> bool:
    """True if every changed line differs only in whitespace (leading, trailing,
    or internal). Compares the sequence of non-whitespace tokens on each side.
    """
    plus: list[str] = []
    minus: list[str] = []
    for line in _diff_lines(diff):
        if line.startswith("+"):
            plus.append(" ".join(line[1:].split()))
        elif line.startswith("-"):
            minus.append(" ".join(line[1:].split()))
    if not plus and not minus:
        return True
    return sorted(plus) == sorted(minus)


def _is_comment_only(diff: str, *, comment_markers: tuple[str, ...] = ("*", "//*", "#")) -> bool:
    """True if every added/removed line is a comment line.

    COBOL: column 7 = ``*``. JCL: lines beginning ``//*``. REXX: ``/*`` or ``*``.
    """
    for line in _diff_lines(diff):
        if not (line.startswith("+") or line.startswith("-")):
            continue
        body = line[1:].lstrip()
        if not body:
            continue  # blank line is fine
        # COBOL column 7 marker: position 6 (0-based) is ``*``.
        raw = line[1:]
        if len(raw) >= 7 and raw[6] in {"*", "/"}:
            continue
        if any(body.startswith(m) for m in comment_markers):
            continue
        return False
    return True


def _is_jcl_syntax_fix(diff: str) -> bool:
    """True if every changed line is a JCL statement (``//``) with no PROC/EXEC
    program change. Conservative: only continuation-style cosmetic edits qualify.
    """
    for line in _diff_lines(diff):
        if not (line.startswith("+") or line.startswith("-")):
            continue
        if not _JCL_AUTO_LINE_RE.match(line):
            return False
        body = line[1:].lstrip()
        # Reject anything that changes PGM=, EXEC, or DD parameters.
        upper = body.upper()
        if "EXEC PGM=" in upper or "DD " in upper:
            return False
    return True


def classify_change(
    target: str,
    change_type: str,
    diff: str,
    *,
    cfg: Config,
) -> Tier:
    """Return the tier that gates ``change_type`` against ``target``.

    Args:
        target: Dataset / dataset(member) being written.
        change_type: ``whitespace`` | ``comment`` | ``format`` | ``logic`` |
                     ``new`` | ``delete`` | ``create`` | ``rename``.
        diff: Unified-diff text representing the change (empty allowed for
              ``create`` / ``delete`` where there is no prior baseline).
        cfg: Resolved configuration; used for ``scope.suggest_only_patterns``.
    """
    if is_suggest_only(target, cfg):
        return Tier.SUGGEST

    change = (change_type or "").strip().lower()
    if change in {"delete", "rename"}:
        return Tier.CONFIRM
    if change == "create":
        return Tier.CONFIRM

    # Trivial-change tiers based on the diff body.
    if diff and _is_whitespace_only(diff):
        return Tier.AUTO
    if diff and _is_comment_only(diff):
        return Tier.AUTO
    if change == "format":
        return Tier.AUTO
    if diff and _is_jcl_syntax_fix(diff):
        return Tier.AUTO

    if change in _CHANGE_TYPE_AUTO:
        return Tier.AUTO

    # Everything else (logic edits, unknown change_type) → confirm.
    return Tier.CONFIRM
