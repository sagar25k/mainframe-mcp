"""Baseline storage for Phase 5 record/replay.

A *baseline* is a recorded sequence of (action, expected_screen) frames
captured during an exploratory session. ``run_test(name)`` replays the
actions and diffs the live screens against the stored ones.

On-disk format is YAML for human-readability and easy diffing in git:

  name: my_test
  description: ISPF 3.4 navigation
  created: "2026-05-25T12:00:00+00:00"
  frames:
    - action:
        kind: aid          # aid | text | none
        value: ENTER       # or text payload
      screen:
        - " 1| ... "
        - " 2| ... "
        ...
    - action: ...
      screen: ...

Baselines live under ``tests/baselines/<name>.yaml`` per README §8.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

import yaml


# ── frame + baseline dataclasses ─────────────────────────────────────────


@dataclass(slots=True)
class FrameAction:
    """A single 3270 action recorded as part of a baseline frame.

    ``kind="none"`` is used for the very first frame (just a starting
    screen with no preceding action — the initial state of the session).
    """

    kind: str   # "aid" | "text" | "none"
    value: str  # AID name (ENTER/PFn/PAn/CLEAR), typed text, or ""

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "value": self.value}

    @classmethod
    def from_dict(cls, data: dict) -> "FrameAction":
        return cls(kind=str(data.get("kind", "none")), value=str(data.get("value", "")))

    @classmethod
    def none(cls) -> "FrameAction":
        return cls(kind="none", value="")


@dataclass(slots=True)
class Frame:
    """One step in a baseline: an action and the screen that resulted."""

    action: FrameAction
    screen: list[str]   # 24 rows, each row-numbered "{i+1:2}| ..."

    def to_dict(self) -> dict:
        return {"action": self.action.to_dict(), "screen": list(self.screen)}

    @classmethod
    def from_dict(cls, data: dict) -> "Frame":
        action = FrameAction.from_dict(data.get("action") or {})
        screen_raw = data.get("screen") or []
        screen = [str(line) for line in screen_raw]
        return cls(action=action, screen=screen)


@dataclass(slots=True)
class Baseline:
    name: str
    description: str
    created: str
    frames: list[Frame] = field(default_factory=list)
    # Regex patterns whose matches are masked out of both screens
    # before a row-by-row diff. Use these for fields that change
    # between runs but are not semantically meaningful: time-of-day
    # banners, IP addresses, terminal IDs, job ids, etc. Each pattern
    # is compiled once per diff call; invalid regex is skipped with
    # a no-op (so a typo in YAML doesn't take the test offline).
    ignore_patterns: list[str] = field(default_factory=list)

    def append(self, action: FrameAction, screen: Iterable[str]) -> None:
        self.frames.append(Frame(action=action, screen=list(screen)))

    def add_ignore_patterns(self, patterns: Iterable[str]) -> int:
        """Add unique regex patterns; returns count of new additions."""
        added = 0
        existing = set(self.ignore_patterns)
        for pat in patterns:
            pat = pat.strip()
            if not pat or pat in existing:
                continue
            self.ignore_patterns.append(pat)
            existing.add(pat)
            added += 1
        return added

    def to_yaml(self) -> str:
        body: dict[str, object] = {
            "name": self.name,
            "description": self.description,
            "created": self.created,
        }
        # Only emit ignore_patterns when present — keeps older baselines
        # YAML-stable when round-tripped.
        if self.ignore_patterns:
            body["ignore_patterns"] = list(self.ignore_patterns)
        body["frames"] = [f.to_dict() for f in self.frames]
        return yaml.safe_dump(body, sort_keys=False, allow_unicode=True)

    @classmethod
    def from_yaml(cls, text: str) -> "Baseline":
        data = yaml.safe_load(text) or {}
        # YAML that parses to a non-mapping (a bare scalar, a list, etc.)
        # would crash .get(). Coerce non-mappings to an empty baseline
        # rather than propagate the AttributeError to the caller.
        if not isinstance(data, dict):
            data = {}
        return cls(
            name=str(data.get("name", "")),
            description=str(data.get("description", "")),
            created=str(data.get("created", "")),
            frames=[Frame.from_dict(f) for f in (data.get("frames") or [])],
            ignore_patterns=[str(p) for p in (data.get("ignore_patterns") or [])],
        )


# ── on-disk store ────────────────────────────────────────────────────────


_NAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def safe_baseline_filename(name: str) -> str:
    """Sanitize a user-provided test name into a filesystem-safe filename."""
    cleaned = _NAME_SAFE_RE.sub("_", name.strip())
    if not cleaned:
        raise ValueError("baseline name must contain at least one safe character")
    return cleaned


class BaselineStore:
    """File-backed CRUD for baselines under a fixed root directory."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _path(self, name: str) -> Path:
        return self._root / f"{safe_baseline_filename(name)}.yaml"

    def root(self) -> Path:
        return self._root

    def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    def save(self, baseline: Baseline) -> Path:
        self._root.mkdir(parents=True, exist_ok=True)
        path = self._path(baseline.name)
        path.write_text(baseline.to_yaml(), encoding="utf-8", newline="\n")
        return path

    def load(self, name: str) -> Baseline | None:
        path = self._path(name)
        if not path.is_file():
            return None
        return Baseline.from_yaml(path.read_text(encoding="utf-8"))

    def list(self) -> list[str]:
        if not self._root.is_dir():
            return []
        return sorted(
            p.stem for p in self._root.glob("*.yaml") if p.is_file()
        )

    def delete(self, name: str) -> bool:
        path = self._path(name)
        if not path.is_file():
            return False
        path.unlink()
        return True


# ── screen diff ──────────────────────────────────────────────────────────


def _compile_ignore_patterns(patterns: Iterable[str] | None) -> list[re.Pattern[str]]:
    """Compile regex patterns; skip (with a no-op) any that fail to parse.

    A typo in a YAML-stored pattern should not take the entire test
    offline — masking is a comparison convenience, not a safety
    invariant. The bad pattern simply doesn't mask anything.
    """
    if not patterns:
        return []
    out: list[re.Pattern[str]] = []
    for pat in patterns:
        if not pat:
            continue
        try:
            out.append(re.compile(pat))
        except re.error:
            continue
    return out


def _mask_row(row: str, compiled: list[re.Pattern[str]]) -> str:
    """Replace each match with same-length spaces. Same length preserves
    column alignment so unrelated rows still diff cleanly."""
    if not compiled:
        return row
    masked = row
    for pat in compiled:
        masked = pat.sub(lambda m: " " * len(m.group(0)), masked)
    return masked


def diff_screens(
    expected: list[str],
    actual: list[str],
    ignore_patterns: Iterable[str] | None = None,
) -> list[tuple[int, str, str]]:
    """Return ``[(row_1based, expected, actual), ...]`` for differing rows.

    Rows are compared after right-strip so trailing-whitespace noise from
    different ISPF versions doesn't trip the diff. When ``ignore_patterns``
    is supplied, each regex match is replaced with same-length spaces in
    both screens before comparison — so e.g. time-of-day fields that
    change between runs don't surface as diff rows. The returned tuples
    contain the ORIGINAL (unmasked) row text so the operator can see
    exactly what differed.
    """
    compiled = _compile_ignore_patterns(ignore_patterns)
    out: list[tuple[int, str, str]] = []
    rows = max(len(expected), len(actual))
    for i in range(rows):
        exp_raw = (expected[i] if i < len(expected) else "").rstrip()
        act_raw = (actual[i] if i < len(actual) else "").rstrip()
        exp_cmp = _mask_row(exp_raw, compiled).rstrip()
        act_cmp = _mask_row(act_raw, compiled).rstrip()
        if exp_cmp != act_cmp:
            out.append((i + 1, exp_raw, act_raw))
    return out


def format_screen_diff(diffs: Iterable[tuple[int, str, str]]) -> str:
    lines: list[str] = []
    for row, exp, act in diffs:
        lines.append(f"row {row}:")
        lines.append(f"  - expected: {exp!r}")
        lines.append(f"  + actual:   {act!r}")
    return "\n".join(lines)


def iter_frames(baseline: Baseline) -> Iterator[tuple[int, Frame]]:
    """Yield ``(1-based-index, frame)`` for each frame in the baseline."""
    for i, frame in enumerate(baseline.frames, start=1):
        yield i, frame


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
