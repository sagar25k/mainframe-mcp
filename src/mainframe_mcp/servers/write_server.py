"""mainframe-write MCP server.

Refuses to start unless BOTH:
  * ``MAINFRAME_MODE=WRITE`` is exported, AND
  * ``--allow-writes`` is passed as a command-line flag.

This double gate is intentional: forgetting either one keeps the read-only
default. The server exposes ALL read tools plus the write tools.
"""
from __future__ import annotations

import argparse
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
    write_tools,
)

INSTRUCTIONS = """\
Read+write mainframe access. Loaded only when MAINFRAME_MODE=WRITE and
--allow-writes are BOTH set at startup.

Write workflow (three-tier autonomy):
  AUTO    - whitespace, comment, format, JCL syntax: applied immediately.
  CONFIRM - logic / new / delete: returns a diff + single-use token; you
            must call confirm_change(token=...) to actually apply.
  SUGGEST - dataset matches scope.suggest_only_patterns: a proposal file
            is written under proposals/; no mainframe write occurs.

Every applied change snapshots the prior member to a workspace git repo
before uploading, then commits the new content with the supplied
description. The workspace lives at config.git.workspace_path.

Out-of-scope datasets (scope.forbidden_patterns / read_only_patterns) are
refused outright with REFUSED:.

All read-server tools are also available here. Errors are prefixed
REFUSED: / ERROR: / CONFIRM: / SUGGESTED: per spec.
"""

logger = logging.getLogger("mainframe_mcp.write_server")


def _gate_check(argv: list[str]) -> None:
    """Refuse to start unless both env + flag are present."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--allow-writes", action="store_true")
    args, _ = parser.parse_known_args(argv)

    cfg = load_config()
    mode = cfg.mode.upper()

    if mode != "WRITE":
        print(
            "REFUSED: mainframe-write server requires MAINFRAME_MODE=WRITE "
            f"(current mode={mode!r}). Refusing to start.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if not args.allow_writes:
        print(
            "REFUSED: mainframe-write server requires --allow-writes flag in "
            "addition to MAINFRAME_MODE=WRITE. Refusing to start.",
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

    # navigation
    mcp.tool()(nav_tools.send_enter)
    mcp.tool()(nav_tools.send_pf)
    mcp.tool()(nav_tools.send_pa)
    mcp.tool()(nav_tools.send_clear)
    mcp.tool()(nav_tools.send_keys)
    mcp.tool()(nav_tools.wait_for_text)
    mcp.tool()(nav_tools.wait_for_screen_change)

    # datasets (read)
    mcp.tool()(dataset_tools.list_datasets)
    mcp.tool()(dataset_tools.list_members)
    mcp.tool()(dataset_tools.read_member)
    mcp.tool()(dataset_tools.get_dataset_info)

    # jobs (full surface: submit + cancel are write-tier)
    mcp.tool()(job_tools.submit_jcl)
    mcp.tool()(job_tools.check_job)
    mcp.tool()(job_tools.fetch_sysout)
    mcp.tool()(job_tools.list_my_jobs)
    mcp.tool()(job_tools.cancel_job)

    # writes
    mcp.tool()(write_tools.edit_member)
    mcp.tool()(write_tools.create_member)
    mcp.tool()(write_tools.delete_member)
    mcp.tool()(write_tools.confirm_change)
    mcp.tool()(write_tools.reject_change)
    mcp.tool()(write_tools.list_pending_changes)
    mcp.tool()(write_tools.propose_change)


def build_server() -> FastMCP:
    cfg = load_config()
    configure_logging(level=cfg.logging.level, path=cfg.logging.path)
    rt = get_runtime()
    # Eagerly init the workspace git repo so the first write doesn't see
    # a "repo missing" error mid-flight.
    rt.git.init_if_needed()
    mcp = FastMCP("mainframe-write", instructions=INSTRUCTIONS)
    _register(mcp)
    return mcp


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    _gate_check(argv)
    server = build_server()
    server.run()


if __name__ == "__main__":
    main()
