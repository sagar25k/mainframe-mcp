"""mainframe-read MCP server: read-only tools (always available)."""
from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from .. import configure_logging
from ..config import load_config
from ..runtime import get_runtime
from ..tools import dataset_tools, job_tools, nav_tools, screen_tools, session_tools

INSTRUCTIONS = """\
Read-only mainframe access via TN3270. Default-on server.

Workflow:
  1. connect()      - open TN3270 socket
  2. login(userid)  - send VTAM logon; password from OS keychain
  3. get_screen()   - read current 24x80 screen
  4. send_enter / send_pf(n) / send_keys(text) - navigate ISPF/TSO
  5. wait_for_text(pattern) - block until a screen change is visible

All tools return strings. Errors are prefixed REFUSED: / ERROR: / CONFIRM:.
"""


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

    # datasets (FTP, read-only)
    mcp.tool()(dataset_tools.list_datasets)
    mcp.tool()(dataset_tools.list_members)
    mcp.tool()(dataset_tools.read_member)
    mcp.tool()(dataset_tools.get_dataset_info)

    # jobs (read-side only — status, sysout, listing)
    mcp.tool()(job_tools.check_job)
    mcp.tool()(job_tools.fetch_sysout)
    mcp.tool()(job_tools.list_my_jobs)


def build_server() -> FastMCP:
    cfg = load_config()
    configure_logging(level=cfg.logging.level, path=cfg.logging.path)
    get_runtime()  # eager init so connect/login can run on first call
    mcp = FastMCP("mainframe-read", instructions=INSTRUCTIONS)
    _register(mcp)
    return mcp


def main() -> None:
    server = build_server()
    server.run()


if __name__ == "__main__":
    main()
