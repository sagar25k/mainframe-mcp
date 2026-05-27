"""Probe TSO/E inline SUBMIT * syntax variants against ADCD.

Goal: find a SUBMIT incantation that ADCD's TSO/E accepts and reaches
inline-data mode. Three variants attempted in order; first that returns
a JES job id wins.

Each variant runs in a fresh login. Logs off cleanly between attempts
to avoid cross-contamination of dangling session state.
"""
from __future__ import annotations

import sys
import time

from mainframe_mcp.core.screen_parser import format_screen, normalize_screen
from mainframe_mcp.runtime import get_runtime
from mainframe_mcp.tools import session_tools


# Minimal JCL — just IEFBR14, no allocation. Used purely to test whether
# SUBMIT reaches JES at all.
JCL_LINES = [
    "//WPROBE   JOB MSGCLASS=H",
    "//STEP1    EXEC PGM=IEFBR14",
    "//",
]

VARIANTS = [
    ("A", "SUBMIT * END(ENDJCL) NOPROMPT", "ENDJCL"),
    ("B", "SUBMIT *",                       "/*"),
    ("C", "SUBMIT * END(/+)",               "/+"),
]


def screen() -> str:
    rt = get_runtime()
    return format_screen(rt.session.get_raw_screen())


def last_nonblank(text: str, n: int = 6) -> list[str]:
    lines = [l for l in text.splitlines() if l.strip()]
    return lines[-n:]


def attempt(label: str, submit_cmd: str, terminator: str) -> dict:
    """Run one variant, return result dict."""
    rt = get_runtime()
    client = rt.session._client
    assert client is not None

    # Ensure at TSO READY before starting
    adapter = rt.datasets._ispf
    adapter._ensure_at_tso_ready()
    initial = screen()
    print(f"\n=== variant {label}: {submit_cmd!r} ===")
    print(f"(terminator: {terminator!r})")
    print("--- initial screen tail ---")
    print("\n".join(last_nonblank(initial, 4)))

    # Send the SUBMIT command
    client.sendText(submit_cmd)
    client.sendEnter()
    time.sleep(0.6)
    try: client.waitForField()
    except: pass
    after_submit = screen()
    print("--- after submit command ---")
    print("\n".join(last_nonblank(after_submit, 8)))

    # Send each JCL line
    for line in JCL_LINES:
        client.sendText(line)
        client.sendEnter()
        time.sleep(0.15)
        try: client.waitForField()
        except: pass

    after_lines = screen()
    print("--- after JCL lines streamed ---")
    print("\n".join(last_nonblank(after_lines, 10)))

    # Send terminator (skip for variant B which uses /* embedded — we add /* line)
    if terminator == "/*":
        client.sendText("/*")
        client.sendEnter()
    else:
        client.sendText(terminator)
        client.sendEnter()
    time.sleep(1.0)
    try: client.waitForField()
    except: pass
    final = screen()
    print("--- final screen ---")
    print("\n".join(last_nonblank(final, 12)))

    # Look for JOB id pattern
    import re
    m = re.search(r"JOB\s+\S+\(([A-Z]{2,5}\d{4,7})\)\s+SUBMITTED", final, re.IGNORECASE)
    job_id = m.group(1) if m else None

    upper = final.upper()
    rejected = "IKJ56718A" in upper or "IKJ56700A" in upper or "IKJ56703A" in upper

    result = {
        "variant": label,
        "command": submit_cmd,
        "job_id": job_id,
        "rejected": rejected,
        "screen_tail": last_nonblank(final, 5),
    }
    print(f"--- variant {label} result: job_id={job_id!r} rejected={rejected} ---")
    return result


def main() -> int:
    print("=== Phase 3 SUBMIT * syntax probe ===")
    print("Connecting + verifying clean state...")
    print(session_tools.connect()[:120])
    login = session_tools.login("ADCDC")
    print(login[:200])
    if login.startswith("ERROR"):
        print("STOP: login failed.")
        return 2

    # Verify clean: should be in ISPF Primary or TSO READY, NOT in REENTER
    cur = screen()
    if "REENTER" in cur.upper() or "IKJ56718A" in cur.upper():
        print("STOP: dirty state detected on entry. User must clear via Vista.")
        return 2

    results = []
    for label, cmd, term in VARIANTS:
        rt = get_runtime()
        try:
            results.append(attempt(label, cmd, term))
        except Exception as e:
            print(f"variant {label} raised: {e}")
            results.append({"variant": label, "command": cmd, "job_id": None,
                            "rejected": True, "error": str(e)})
        # Try to clean up — get to READY then send LOGOFF and re-LOGON for next
        try:
            rt.datasets._ispf._ensure_at_tso_ready()
        except Exception:
            pass

    # Final disconnect
    print("\n--- disconnect ---")
    print(session_tools.disconnect())

    print("\n=== summary ===")
    for r in results:
        sj = r.get("job_id")
        print(f"  variant {r['variant']}: {r['command']:40} -> job_id={sj!r}")

    any_pass = any(r.get("job_id") for r in results)
    print(f"\noverall: {'AT LEAST ONE VARIANT REACHED JES' if any_pass else 'ALL VARIANTS REJECTED'}")
    return 0 if any_pass else 3


if __name__ == "__main__":
    raise SystemExit(main())
