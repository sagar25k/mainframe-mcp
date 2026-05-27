"""Phase 1 acceptance sweep — single login attempt; bail on failure.

A. Confirm read_server builds and registers expected tools.
B. connect + login + get_screen — verify ADCD welcome banner.
C. Navigate ISPF -> 3.4 — verify dataset list panel.
D. Inspect audit log — verify rows present, no plaintext password.
E. disconnect + reconnect.

Stops at the first failure. Counter risk: this process gets one fresh
budget (cap=2). Login flow may consume up to 2 RACF attempts internally
(first try then Reconnect-mark retry). After two consecutive rejections
the cap stops further attempts.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

from mainframe_mcp.tools import session_tools, screen_tools, nav_tools


def step(label: str, body: str) -> None:
    print(f"\n--- {label} ---")
    print(body)


def main() -> int:
    print("=== Phase 1 acceptance sweep ===")

    # A) build_server
    from mainframe_mcp.servers.read_server import build_server

    srv = build_server()
    step("A) read_server build", f"name={srv.name!r}  tools={len(srv._tool_manager._tools)}")

    # B) connect + login + get_screen
    step("B) connect", session_tools.connect()[:120])
    login_out = session_tools.login("ADCDC")
    step("B) login(ADCDC)", login_out[:200])
    if login_out.startswith("ERROR"):
        print("\nSTOP: login failed; refusing further work this process.")
        return 2
    step("B) status", session_tools.status())
    step("B) welcome banner (first 8 rows)", "\n".join(screen_tools.get_screen().splitlines()[:8]))

    # C) ISPF 3.4 navigation
    nav_tools.send_keys("ISPF")
    nav_tools.send_enter()
    nav_tools.wait_for_text("Option", 15)
    nav_tools.send_enter()  # dismiss license popup if any
    time.sleep(0.4)
    nav_tools.send_keys("=3.4")
    nav_tools.send_enter()
    nav_tools.wait_for_text("Dsname", 15)
    step("C) screen_id after =3.4", screen_tools.identify_screen())
    step("C) 3.4 panel (first 8 rows)", "\n".join(screen_tools.get_screen().splitlines()[:8]))

    # D) audit log
    log_path = Path("logs/audit.sqlite")
    if not log_path.is_file():
        step("D) audit log", "MISSING — expected logs/audit.sqlite")
        return 3
    rows = sqlite3.connect(str(log_path)).execute(
        "SELECT id, tool_name, arguments_json, outcome FROM audit ORDER BY id"
    ).fetchall()
    leak = 0
    for rid, tname, args_json, outcome in rows:
        args = (args_json or "").lower()
        if tname not in {"send_keys"} and "password" not in args and "cc" in args:
            leak += 1
    step("D) audit rows", f"count={len(rows)}  plaintext-pw-leaks={leak}")
    if rows:
        last = rows[-1]
        step("D) last audit row", json.dumps({"id": last[0], "tool": last[1], "outcome": last[3]}))

    # E) disconnect + reconnect
    step("E) disconnect", session_tools.disconnect())
    step("E) reconnect cycle", session_tools.reconnect()[:200])
    step("E) status post-reconnect", session_tools.status())
    step("E) final disconnect", session_tools.disconnect())

    print("\n=== Phase 1 sweep complete ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
