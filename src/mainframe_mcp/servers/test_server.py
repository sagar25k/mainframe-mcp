"""mainframe-test MCP server (Phase 5).

Loaded only when ``MAINFRAME_MODE=TEST`` is set at startup. Exposes the
five test-server tools from README §9 plus the standard read-server
tools (session, screen, nav, dataset reads, job status/sysout).

Write tools are NOT loaded — test mode is for recording and replaying
flows, never for editing mainframe state.
"""
from __future__ import annotations

import logging
import sys

from mcp.server.fastmcp import FastMCP

from .. import configure_logging
from ..config import load_config
from ..runtime import get_runtime
from ..tools import (
    dataset_tools,
    job_tools,
    nav_tools,
    screen_tools,
    session_tools,
    test_tools,
)

INSTRUCTIONS = """\
Record / replay / diff mainframe screen flows. Loaded only when
MAINFRAME_MODE=TEST is set at startup.

Recording a baseline:
  1. Drive the session through the flow you want to record using the
     standard nav tools (send_enter, send_pf, send_keys, login, …).
  2. After each step, call capture_baseline("<name>"). The current
     screen and the most recent action are appended as one frame.
  3. Repeat until the flow is complete.

Replaying:
  - run_test("<name>") walks every recorded frame, sends its action,
    and diffs the live screen against the recorded one. Returns PASS
    on full match; FAIL with per-frame row-level diff otherwise.

Other:
  - compare_screens(actual, baseline_name) — ad-hoc diff against the
    last frame of a baseline.
  - list_baselines() / delete_baseline(name, token) — manage stored
    YAML baselines under tests/baselines/.

Baselines are plain YAML files committed alongside the repo so
regressions surface in git diff.
"""

logger = logging.getLogger("mainframe_mcp.test_server")


def _gate_check(argv: list[str]) -> None:
    """Refuse to start unless MAINFRAME_MODE=TEST."""
    cfg = load_config()
    mode = cfg.mode.upper()
    if mode != "TEST":
        print(
            "REFUSED: mainframe-test server requires MAINFRAME_MODE=TEST "
            f"(current mode={mode!r}). Refusing to start.",
            file=sys.stderr,
        )
        raise SystemExit(2)


def _register(mcp: FastMCP) -> None:
    # session lifecycle
    mcp.tool()(session_tools.connect)
    mcp.tool()(session_tools.login)
    mcp.tool()(session_tools.disconnect)
    mcp.tool()(session_tools.status)
    mcp.tool()(session_tools.reconnect)
    mcp.tool()(session_tools.force_cleanup)

    # screen reads
    mcp.tool()(screen_tools.get_screen)
    mcp.tool()(screen_tools.find_text)
    mcp.tool()(screen_tools.get_text_at)
    mcp.tool()(screen_tools.analyze_screen_fields)
    mcp.tool()(screen_tools.identify_screen)
    mcp.tool()(screen_tools.check_for_errors)

    # navigation — these are how a flow is recorded
    mcp.tool()(nav_tools.send_enter)
    mcp.tool()(nav_tools.send_pf)
    mcp.tool()(nav_tools.send_pa)
    mcp.tool()(nav_tools.send_clear)
    mcp.tool()(nav_tools.send_keys)
    mcp.tool()(nav_tools.wait_for_text)
    mcp.tool()(nav_tools.wait_for_screen_change)

    # dataset reads (read-only)
    mcp.tool()(dataset_tools.list_datasets)
    mcp.tool()(dataset_tools.list_members)
    mcp.tool()(dataset_tools.read_member)
    mcp.tool()(dataset_tools.get_dataset_info)

    # job status / sysout (read-side, useful for verifying batch flow
    # outcomes recorded into a baseline)
    mcp.tool()(job_tools.check_job)
    mcp.tool()(job_tools.fetch_sysout)
    mcp.tool()(job_tools.list_my_jobs)

    # test surface
    mcp.tool()(test_tools.capture_baseline)
    mcp.tool()(test_tools.run_test)
    mcp.tool()(test_tools.compare_screens)
    mcp.tool()(test_tools.list_baselines)
    mcp.tool()(test_tools.delete_baseline)


def build_server() -> FastMCP:
    cfg = load_config()
    configure_logging(level=cfg.logging.level, path=cfg.logging.path)
    get_runtime()  # eager init so the first tool call doesn't pay the cost
    mcp = FastMCP("mainframe-test", instructions=INSTRUCTIONS)
    _register(mcp)
    return mcp


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    _gate_check(argv)
    server = build_server()
    server.run()


if __name__ == "__main__":
    main()
