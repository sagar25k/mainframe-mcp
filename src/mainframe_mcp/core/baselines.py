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

    def append(self, action: FrameAction, screen: Iterable[str]) -> None:
        self.frames.append(Frame(action=action, screen=list(screen)))

    def to_yaml(self) -> str:
        body = {
            "name": self.name,
            "description": self.description,
            "created": self.created,
            "frames": [f.to_dict() for f in self.frames],
        }
        return yaml.safe_dump(body, sort_keys=False, allow_unicode=True)

    @classmethod
    def from_yaml(cls, text: str) -> "Baseline":
        data = yaml.safe_load(text) or {}
        return cls(
            name=str(data.get("name", "")),
            description=str(data.get("description", "")),
            created=str(data.get("created", "")),
            frames=[Frame.from_dict(f) for f in (data.get("frames") or [])],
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


def diff_screens(expected: list[str], actual: list[str]) -> list[tuple[int, str, str]]:
    """Return ``[(row_1based, expected, actual), ...]`` for differing rows.

    Rows are compared after right-strip so trailing-whitespace noise from
    different ISPF versions doesn't trip the diff. The returned list is
    empty when the two screens match.
    """
    out: list[tuple[int, str, str]] = []
    rows = max(len(expected), len(actual))
    for i in range(rows):
        exp = (expected[i] if i < len(expected) else "").rstrip()
        act = (actual[i] if i < len(actual) else "").rstrip()
        if exp != act:
            out.append((i + 1, exp, act))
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
