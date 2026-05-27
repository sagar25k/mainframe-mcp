"""Test-server tools (Phase 5): record / replay / compare baselines.

Tool surface matches README §9:

  capture_baseline(test_name, description="")           -> str
  run_test(test_name)                                    -> str
  compare_screens(actual, baseline_name)                 -> str
  list_baselines()                                       -> str
  delete_baseline(test_name, confirm_token)              -> str

Recording model
---------------
A baseline is a sequence of (action, expected_screen) frames. Each call
to ``capture_baseline(name)`` appends one frame to that baseline:

  - the *action* is whatever the last nav/session tool issued
    (read from ``runtime.last_action``);
  - the *expected_screen* is the current 24x80 screen.

To record a flow, the AI alternates between issuing nav tools
(send_enter / send_pf / send_keys / login / etc) and calling
``capture_baseline("<name>")`` after each step. The first capture has
``action.kind == "none"`` because no prior action lives in the runtime
state at fresh start; subsequent captures pick up whatever AID or text
was just sent.

Replay model
------------
``run_test(name)`` walks the recorded frames in order, sending each
action via the session and comparing the resulting screen to the
recorded one (row-by-row, trailing-whitespace ignored). Returns
``PASS`` if every frame matches; ``FAIL`` with a per-frame row diff
otherwise.
"""
from __future__ import annotations

from ..core.baselines import (
    Baseline,
    BaselineStore,
    FrameAction,
    diff_screens,
    format_screen_diff,
    safe_baseline_filename,
    utc_now_iso,
)
from ..core.screen_parser import format_screen, normalize_screen
from ..runtime import get_runtime, tool_wrapper


# ── helpers ────────────────────────────────────────────────────────────────


def _replay_action(action: FrameAction) -> None:
    """Issue the recorded action via the live session."""
    rt = get_runtime()
    if action.kind == "aid":
        rt.session.send_aid(action.value)
    elif action.kind == "text":
        rt.session.send_text(action.value)
    elif action.kind == "none":
        # Starting frame — nothing to do. The session is expected to be
        # in the recorded starting state before run_test is called.
        return
    else:
        raise ValueError(f"unknown action kind: {action.kind!r}")


def _current_screen_rows() -> list[str]:
    """Snapshot the live screen as row-numbered text (24 rows)."""
    rt = get_runtime()
    raw = rt.session.get_raw_screen()
    formatted = format_screen(raw)
    return formatted.splitlines()


# ── tools ──────────────────────────────────────────────────────────────────


@tool_wrapper("capture_baseline", arg_keys=("test_name", "description", "ignore_patterns"))
def capture_baseline(
    test_name: str,
    description: str = "",
    ignore_patterns: str = "",
) -> str:
    """Append the current screen + the last action to a baseline.

    Creates the baseline file on the first call. On subsequent calls,
    ``description`` is only set if the existing baseline's description
    is empty (so repeated captures don't overwrite a prior description
    with an empty string). ``ignore_patterns`` is merged into the
    baseline's stored regex list on every call — duplicates are deduped,
    invalid regex is rejected silently (a typo doesn't take the test
    offline; it just doesn't mask anything).

    Args:
        test_name: Logical name for the test. Stored as
            ``tests/baselines/<safe_name>.yaml``.
        description: Optional one-line description, recorded on first
            capture only.
        ignore_patterns: Comma-separated regex patterns whose matches
            are masked out before diffing. Use for time-of-day banners,
            terminal IDs, job ids, IP addresses — any field that changes
            between runs but isn't semantically meaningful. Example:
            ``"DATE \\d{4}/\\d{2}/\\d{2}, TIME \\d{2}:\\d{2}:\\d{2}"``.
    """
    if not test_name or not test_name.strip():
        return "REFUSED: test_name is required"
    rt = get_runtime()
    try:
        safe_baseline_filename(test_name)
    except ValueError as e:
        return f"REFUSED: {e}"

    existing = rt.baselines.load(test_name)
    if existing is None:
        baseline = Baseline(
            name=test_name.strip(),
            description=description or "",
            created=utc_now_iso(),
        )
    else:
        baseline = existing
        if description and not baseline.description:
            baseline.description = description

    added_patterns = 0
    if ignore_patterns:
        new_patterns = [p for p in (s.strip() for s in ignore_patterns.split(",")) if p]
        added_patterns = baseline.add_ignore_patterns(new_patterns)

    rows = _current_screen_rows()
    baseline.append(rt.last_action, rows)
    rt.baselines.save(baseline)

    note = f" (+{added_patterns} ignore pattern(s))" if added_patterns else ""
    return (
        f"OK: captured frame {len(baseline.frames)} of baseline "
        f"{test_name!r} (action={rt.last_action.kind}:{rt.last_action.value!r})"
        f"{note}"
    )


@tool_wrapper("run_test", arg_keys=("test_name",))
def run_test(test_name: str) -> str:
    """Replay a baseline's recorded actions and diff each resulting screen.

    Walks every recorded frame in order. For each frame, sends the
    recorded action and compares the live screen to the recorded
    screen (row-by-row, trailing whitespace ignored). The first frame's
    action is normally ``none`` — the session is expected to be in the
    recorded starting state.

    Args:
        test_name: Baseline name (same string passed to capture_baseline).
    """
    if not test_name or not test_name.strip():
        return "REFUSED: test_name is required"
    rt = get_runtime()
    baseline = rt.baselines.load(test_name)
    if baseline is None:
        return f"ERROR: baseline not found: {test_name}"
    if not baseline.frames:
        return f"ERROR: baseline {test_name!r} has no frames"

    failures: list[tuple[int, list[tuple[int, str, str]]]] = []
    for index, frame in enumerate(baseline.frames, start=1):
        _replay_action(frame.action)
        actual = _current_screen_rows()
        diffs = diff_screens(frame.screen, actual, ignore_patterns=baseline.ignore_patterns)
        if diffs:
            failures.append((index, diffs))

    if not failures:
        return f"PASS: {len(baseline.frames)} frame(s) match baseline {test_name!r}"

    body = [
        f"FAIL: {len(failures)} of {len(baseline.frames)} frame(s) differed "
        f"from baseline {test_name!r}"
    ]
    for index, diffs in failures:
        body.append(f"\n--- frame {index} ---")
        body.append(format_screen_diff(diffs))
    return "\n".join(body)


@tool_wrapper("compare_screens", arg_keys=("actual", "baseline_name"))
def compare_screens(actual: str, baseline_name: str) -> str:
    """Diff a screen blob against the LAST frame of a stored baseline.

    Useful for ad-hoc verification without a full replay. ``actual`` may
    be either a row-numbered formatted screen (``{i+1:2}| ...``) or raw
    24x80 text — both are normalised before comparison.

    Args:
        actual: Live screen text to verify.
        baseline_name: Name of a baseline to compare against. The last
            frame's screen is used as the expected state.
    """
    rt = get_runtime()
    baseline = rt.baselines.load(baseline_name)
    if baseline is None:
        return f"ERROR: baseline not found: {baseline_name}"
    if not baseline.frames:
        return f"ERROR: baseline {baseline_name!r} has no frames"

    expected = baseline.frames[-1].screen
    if actual is None or not str(actual).strip():
        return "REFUSED: actual screen is empty"

    # Accept either row-numbered or raw 24x80 text. The diff is row-based
    # after right-strip, so as long as both sides are split into 24 rows
    # the comparison is robust.
    if "|" in actual.splitlines()[0]:
        actual_rows = actual.splitlines()
    else:
        actual_rows = format_screen(actual).splitlines()

    diffs = diff_screens(expected, actual_rows, ignore_patterns=baseline.ignore_patterns)
    if not diffs:
        return f"PASS: actual matches last frame of {baseline_name!r}"
    return f"FAIL: differs from last frame of {baseline_name!r}\n" + format_screen_diff(diffs)


@tool_wrapper("list_baselines")
def list_baselines() -> str:
    """List every saved baseline by name."""
    rt = get_runtime()
    names = rt.baselines.list()
    if not names:
        return "(no baselines saved)"
    return f"{len(names)} baseline(s):\n" + "\n".join(names)


@tool_wrapper("delete_baseline", arg_keys=("test_name", "confirm_token"))
def delete_baseline(test_name: str, confirm_token: str) -> str:
    """Delete a stored baseline. Two-call CONFIRM-tier (irreversible).

    First call with any placeholder token returns a fresh single-use
    token. Second call with that token actually deletes the YAML file.

    Args:
        test_name: Baseline name to delete.
        confirm_token: Token from the first call. ``"none"`` requests one.
    """
    if not test_name or not test_name.strip():
        return "REFUSED: test_name is required"
    rt = get_runtime()
    if not rt.baselines.exists(test_name):
        return f"ERROR: baseline not found: {test_name}"

    pending = rt.tokens.consume(confirm_token)
    if (
        pending is not None
        and pending.payload.get("op") == "delete_baseline"
        and pending.target == test_name
    ):
        ok = rt.baselines.delete(test_name)
        return f"OK: deleted baseline {test_name}" if ok else f"ERROR: failed to delete {test_name}"

    issued = rt.tokens.issue(
        target=test_name,
        change_type="delete_baseline",
        description=f"delete baseline {test_name}",
        diff="",
        payload={"op": "delete_baseline"},
    )
    return (
        "CONFIRM: baseline delete requires explicit approval\n"
        f"target: {test_name}\n"
        f"tier: confirm\n"
        f"reason: baseline deletion is irreversible\n"
        f"token: {issued.token}\n"
        f"expires in: {rt.cfg.safety.require_confirmation_token_minutes} minute(s)\n\n"
        f"To apply:  delete_baseline(test_name=\"{test_name}\", confirm_token=\"{issued.token}\")\n"
        f"To reject: reject_change(token=\"{issued.token}\")"
    )
