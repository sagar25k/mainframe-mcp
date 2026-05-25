"""Import-only smoke test: verifies package wiring without touching a mainframe."""
from __future__ import annotations

import sys


def main() -> int:
    try:
        from mainframe_mcp import configure_logging  # noqa: F401
        from mainframe_mcp.config import load_config
        from mainframe_mcp.audit import AuditLog
        from mainframe_mcp.core.session import MainframeSession, VALID_AIDS
        from mainframe_mcp.core.screen_parser import format_screen, identify_screen
        from mainframe_mcp.safety.abend import detect_abend
        from mainframe_mcp.safety.rate_limiter import TokenBucket
        from mainframe_mcp.servers.read_server import build_server
    except Exception as e:
        print(f"IMPORT FAILED: {e}", file=sys.stderr)
        return 1

    cfg = load_config()
    print(f"cfg loaded: host={cfg.mainframe.host}:{cfg.mainframe.port} mode={cfg.mode}")
    print(f"AID keys: {len(VALID_AIDS)}")
    print(f"screen_id for empty: {identify_screen('')}")
    print(f"abend detect S0C7: {detect_abend('JOB FAILED S0C7 AT OFFSET 0123')}")
    bucket = TokenBucket(60, 10)
    bucket.acquire(timeout=1)
    print("rate limiter ok")
    server = build_server()
    print(f"server built: {server.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
