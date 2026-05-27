"""Phase 5 acceptance sweep — record / replay / compare baselines.

README §8 Phase 5 acceptance criteria (mapped to runnable checks):

  A. Recording a 3-screen ISPF navigation flow creates a baseline file.
  B. Replaying it against the same target produces PASS.
  C. Replaying against an intentionally-changed screen produces a
     clear diff and FAIL.
  D. ignore-region (regex pattern) masks a time-of-day field so a
     real, expected divergence between runs is excluded.

Phase 5 unit tests already pin the per-function contracts; this
sweep mirrors phase4_verify.py's structure end-to-end and exercises
the FULL recorded-flow path with a deterministic mock session
(rather than ADCD), so it can be re-run offline whenever the host
is unavailable. The recorded-flow logic is the same whether the
screens come from p3270 or from a stub — the live-runbook
acceptance is a thin wrapper on top of what's covered here.

This script is offline-only: no ADCD contact. Live ISPF-banner
replay against the host is a future task once Phase 4 live-verify
clears.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Sequence
from unittest.mock import MagicMock

import mainframe_mcp.runtime as runtime_mod
from mainframe_mcp.core.baselines import FrameAction


# ── tiny step / expect helpers (Phase 3/4 idiom) ─────────────────────────


def step(label: str, body: str = "") -> None:
    print(f"\n--- {label} ---")
    if body:
        print(body)


def expect(label: str, condition: bool, detail: str = "") -> bool:
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {label}{(': ' + detail) if detail else ''}")
    return condition


# ── deterministic mock session ───────────────────────────────────────────


class _MockSession:
    """Replays a fixed sequence of 24x80 screens, one per action.

    Each call to ``get_raw_screen()`` returns the screen at the
    current cursor. Each action (``send_aid`` or ``send_text``)
    advances the cursor. Used to prove the record/replay loop end-
    to-end without a real 3270 host.
    """

    def __init__(self, screens: Sequence[str]) -> None:
        self._screens = list(screens)
        self._cursor = 0

    def get_raw_screen(self) -> str:
        return self._screens[self._cursor]

    def send_aid(self, key: str) -> None:
        self._cursor = min(self._cursor + 1, len(self._screens) - 1)

    def send_text(self, text: str) -> None:
        self._cursor = min(self._cursor + 1, len(self._screens) - 1)

    def reset(self) -> None:
        self._cursor = 0


# ── ISPF-style screens (60 cols, padded to 80 in format_screen) ──────────


def _screen(top_line: str) -> str:
    """Build a 24x80 raw screen with ``top_line`` at row 1 and
    blanks below. Lines that exceed 80 cols are truncated."""
    row1 = (top_line + " " * 80)[:80]
    return row1 + ("\n" + " " * 80) * 23


_BASELINE_SCREENS = [
    _screen("ISPF Primary Option Menu                   TIME 12:34:56"),
    _screen("Option ===> 3.4                                          "),
    _screen("Data Set List Utility                       TIME 12:34:57"),
]

_REPLAY_SCREENS_MATCHING = list(_BASELINE_SCREENS)

# Same flow, but with the time field different (proves ignore-region)
# AND with a deliberately divergent payload on row 1 of the third
# screen (proves diff still surfaces real changes).
_REPLAY_SCREENS_TIME_ONLY_DRIFT = [
    _screen("ISPF Primary Option Menu                   TIME 09:01:22"),
    _screen("Option ===> 3.4                                          "),
    _screen("Data Set List Utility                       TIME 09:01:23"),
]
_REPLAY_SCREENS_REAL_DRIFT = [
    _screen("ISPF Primary Option Menu                   TIME 12:34:56"),
    _screen("Option ===> 3.4                                          "),
    _screen("Data Set List Utility (CHANGED)            TIME 12:34:57"),
]


# ── runtime bootstrap ─────────────────────────────────────────────────────


def _make_runtime(tmp_root: Path, session: _MockSession):
    """Build a Phase-5-only runtime: real BaselineStore on disk, mock
    session, real tokens + audit + abend_state from get_runtime()."""
    import os

    os.environ["MAINFRAME_MODE"] = "TEST"
    cfg_yaml = tmp_root / "config.yaml"
    cfg_yaml.write_text(
        "scope:\n"
        "  allowed_datasets: ['ADCDC.*']\n"
        "  forbidden_patterns: ['SYS1.*']\n"
        "git:\n"
        f"  workspace_path: '{(tmp_root / 'ws').as_posix()}'\n"
        "  auto_commit: true\n"
        "  commit_author_name: 'test'\n"
        "  commit_author_email: 'test@example.com'\n"
        "safety:\n"
        f"  audit_log_path: '{(tmp_root / 'audit.sqlite').as_posix()}'\n"
        "  abend_lockout_calls: 3\n",
        encoding="utf-8",
    )
    os.environ["MAINFRAME_CONFIG"] = str(cfg_yaml)
    runtime_mod._runtime = None
    rt = runtime_mod.get_runtime()

    # Patch the runtime's session with our deterministic stub. The
    # tools call rt.session.get_raw_screen / send_aid / send_text.
    rt.session.get_raw_screen = session.get_raw_screen  # type: ignore[assignment]
    rt.session.send_aid = session.send_aid  # type: ignore[assignment]
    rt.session.send_text = session.send_text  # type: ignore[assignment]
    rt.session.ensure_connected = MagicMock(return_value=None)

    # Point the BaselineStore at a fresh dir under tmp_root so the run
    # is hermetic and re-runnable.
    from mainframe_mcp.core.baselines import BaselineStore
    rt.baselines = BaselineStore(tmp_root / "baselines")
    return rt


def _record_three_frames(rt, test_name: str, ignore_patterns: str = "") -> None:
    """Capture three frames, simulating an ISPF nav flow.

    Frame 1: starting state (last_action = none) — at ISPF Primary.
    Frame 2: after send_text('3.4') — at Option panel.
    Frame 3: after send_aid('ENTER') — at Data Set List.
    """
    from mainframe_mcp.tools import test_tools

    # Frame 1: initial state. last_action remains the runtime default.
    out = test_tools.capture_baseline(test_name, "ispf 3.4 flow",
                                      ignore_patterns=ignore_patterns)
    print(f"  [cap1] {out[:120]}")

    # Step the mock to the next screen and record action.
    rt.session.send_text("3.4")
    rt.last_action = FrameAction(kind="text", value="3.4")
    out = test_tools.capture_baseline(test_name)
    print(f"  [cap2] {out[:120]}")

    rt.session.send_aid("ENTER")
    rt.last_action = FrameAction(kind="aid", value="ENTER")
    out = test_tools.capture_baseline(test_name)
    print(f"  [cap3] {out[:120]}")


# ── main sweep ────────────────────────────────────────────────────────────


def main() -> int:
    print("=== Phase 5 acceptance sweep (offline) ===")

    tmp_root = Path("./.phase5_tmp").resolve()
    if tmp_root.exists():
        shutil.rmtree(tmp_root)
    tmp_root.mkdir(parents=True)

    results: list[bool] = []

    # ── Case A: recording 3 screens creates a baseline file ───────────
    step("A) capture_baseline 3 frames creates baseline file")
    session = _MockSession(_BASELINE_SCREENS)
    rt = _make_runtime(tmp_root, session)
    from mainframe_mcp.tools import test_tools
    _record_three_frames(rt, "ispf_flow")
    yaml_path = tmp_root / "baselines" / "ispf_flow.yaml"
    results.append(expect("YAML file written", yaml_path.is_file(), str(yaml_path)))
    loaded = rt.baselines.load("ispf_flow")
    results.append(expect("baseline has 3 frames", loaded is not None and len(loaded.frames) == 3,
                          f"frames={len(loaded.frames) if loaded else None}"))
    results.append(expect("first frame action is 'none'",
                          loaded is not None and loaded.frames[0].action.kind == "none"))
    results.append(expect("second frame action is text:'3.4'",
                          loaded is not None
                          and loaded.frames[1].action.kind == "text"
                          and loaded.frames[1].action.value == "3.4"))
    results.append(expect("third frame action is aid:ENTER",
                          loaded is not None
                          and loaded.frames[2].action.kind == "aid"
                          and loaded.frames[2].action.value == "ENTER"))

    # ── Case B: replay matching session produces PASS ─────────────────
    step("B) run_test against identical session → PASS")
    session.reset()
    rt.last_action = FrameAction.none()
    out = test_tools.run_test("ispf_flow")
    print(f"  {out[:200]}")
    results.append(expect("run_test returns PASS", out.startswith("PASS:"), out[:80]))

    # ── Case C: replay diverging session produces FAIL with diff ─────
    step("C) run_test against changed session → FAIL with row diff")
    fail_session = _MockSession(_REPLAY_SCREENS_REAL_DRIFT)
    rt.session.get_raw_screen = fail_session.get_raw_screen  # type: ignore[assignment]
    rt.session.send_aid = fail_session.send_aid  # type: ignore[assignment]
    rt.session.send_text = fail_session.send_text  # type: ignore[assignment]
    rt.last_action = FrameAction.none()
    out = test_tools.run_test("ispf_flow")
    print(f"  {out[:300]}")
    results.append(expect("run_test returns FAIL", out.startswith("FAIL:"), out[:80]))
    results.append(expect("FAIL output names the divergent row", "row" in out.lower()))
    results.append(expect("FAIL output shows expected and actual",
                          "expected" in out and "actual" in out))
    results.append(expect("CHANGED token appears in diff body", "CHANGED" in out))

    # ── Case D: ignore-region masks time-of-day → PASS ────────────────
    step("D) capture w/ ignore_patterns; time-only drift → PASS")
    # Fresh baseline with the time-pattern stored as an ignore region.
    drift_session = _MockSession(_BASELINE_SCREENS)
    rt.session.get_raw_screen = drift_session.get_raw_screen  # type: ignore[assignment]
    rt.session.send_aid = drift_session.send_aid  # type: ignore[assignment]
    rt.session.send_text = drift_session.send_text  # type: ignore[assignment]
    rt.last_action = FrameAction.none()
    _record_three_frames(rt, "ispf_flow_masked",
                         ignore_patterns=r"TIME \d{2}:\d{2}:\d{2}")

    # Replay against the time-drifted session.
    time_drift = _MockSession(_REPLAY_SCREENS_TIME_ONLY_DRIFT)
    rt.session.get_raw_screen = time_drift.get_raw_screen  # type: ignore[assignment]
    rt.session.send_aid = time_drift.send_aid  # type: ignore[assignment]
    rt.session.send_text = time_drift.send_text  # type: ignore[assignment]
    rt.last_action = FrameAction.none()
    out = test_tools.run_test("ispf_flow_masked")
    print(f"  {out[:200]}")
    results.append(expect("time-only drift masked → PASS", out.startswith("PASS:"), out[:80]))

    loaded_masked = rt.baselines.load("ispf_flow_masked")
    results.append(expect("ignore_patterns persisted in baseline YAML",
                          loaded_masked is not None
                          and loaded_masked.ignore_patterns == [r"TIME \d{2}:\d{2}:\d{2}"]))

    # ── Case E: list_baselines reports both ───────────────────────────
    step("E) list_baselines")
    out = test_tools.list_baselines()
    print(f"  {out[:200]}")
    results.append(expect("list_baselines includes ispf_flow", "ispf_flow" in out))
    results.append(expect("list_baselines includes ispf_flow_masked", "ispf_flow_masked" in out))

    # ── Case F: delete_baseline two-call CONFIRM lifecycle ────────────
    step("F) delete_baseline confirm-token lifecycle")
    first = test_tools.delete_baseline("ispf_flow_masked", "none")
    print(f"  first call:\n  {first[:300]}")
    results.append(expect("first call returns CONFIRM", first.startswith("CONFIRM:")))
    import re as _re
    token_match = _re.search(r"token: (\S+)", first)
    token = token_match.group(1) if token_match else None
    results.append(expect("CONFIRM carries a token", token is not None))
    if token:
        second = test_tools.delete_baseline("ispf_flow_masked", token)
        print(f"  second call: {second[:120]}")
        results.append(expect("second call returns OK", second.startswith("OK: deleted")))
        results.append(expect("baseline file removed",
                              not (tmp_root / "baselines" / "ispf_flow_masked.yaml").is_file()))

    # ── Case G: delete refused on non-existent baseline ───────────────
    step("G) delete_baseline on non-existent name → ERROR")
    out = test_tools.delete_baseline("nope", "none")
    print(f"  {out[:120]}")
    results.append(expect("ERROR: baseline not found", out.startswith("ERROR: baseline not found")))

    # ── Case H: empty test_name refused everywhere ────────────────────
    step("H) capture/run/delete refuse empty test_name")
    results.append(expect("capture_baseline refuses empty",
                          test_tools.capture_baseline("").startswith("REFUSED:")))
    results.append(expect("run_test refuses empty",
                          test_tools.run_test("").startswith("REFUSED:")))
    results.append(expect("delete_baseline refuses empty",
                          test_tools.delete_baseline("", "none").startswith("REFUSED:")))

    # ── Case I: from_yaml resilient to malformed YAML ─────────────────
    step("I) malformed YAML loader resilience")
    junk = tmp_root / "baselines" / "junk.yaml"
    junk.write_text("just a scalar string", encoding="utf-8")
    from mainframe_mcp.core.baselines import Baseline
    parsed = Baseline.from_yaml(junk.read_text(encoding="utf-8"))
    results.append(expect("malformed YAML → empty Baseline (no crash)",
                          parsed.frames == [] and parsed.ignore_patterns == []))

    # ── cleanup ───────────────────────────────────────────────────────
    print("\n=== Phase 5 sweep result ===")
    passed = sum(1 for r in results if r)
    total = len(results)
    print(f"{passed}/{total} checks passed")

    # Always clean up the tmp dir so re-runs start fresh.
    runtime_mod._runtime = None
    shutil.rmtree(tmp_root, ignore_errors=True)
    return 0 if passed == total else 3


if __name__ == "__main__":
    raise SystemExit(main())
