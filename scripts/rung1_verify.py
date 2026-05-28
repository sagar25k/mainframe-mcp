"""Rung 1 — Hello World batch via IEBGENER, full write→submit→check→read.

First real end-to-end exercise of the Phase 4 path with the bounded
session layer (connect/login timeouts), Hercules-banner auto-reconnect
(FIX 2), and bounded force-kill teardown (FIX 1) in place.

Flow:
  1. connect + login ADCDC  (prints phase/login state progression)
  2. allocate a run-unique PDS
  3. create_member the IEBGENER JCL  → CONFIRM token + diff → confirm
  4. submit_jcl                       → job_id
  5. check_job poll to completion     → final state + RC
  6. fetch_sysout                      → show SYSUT2 (HELLO line)
  7. cleanup run-PDS (RC-verified) + clean disconnect

Single login. Stops on first failure with evidence. Run with
MAINFRAME_MODE=WRITE.
"""
from __future__ import annotations

import logging
import re
import sys
import time
from pathlib import Path

# Allow `python scripts/rung1_verify.py` (sys.path[0]=scripts/) to import
# the sibling phase4_verify helpers via the `scripts` package.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")

from mainframe_mcp.runtime import get_runtime
from mainframe_mcp.tools import dataset_tools, job_tools, session_tools, write_tools
from scripts.phase4_verify import (
    bootstrap_pds,
    cleanup_pds_verified,
    make_run_pds_name,
)


# Inner JOB-card name is userid + 1 char (ADCDC + H) so TSO
# STATUS/OUTPUT/CANCEL can query it — see jcl_writer.make_jobname.
_JCL = (
    "//ADCDCH   JOB MSGCLASS=H\n"
    "//STEP1    EXEC PGM=IEBGENER\n"
    "//SYSPRINT DD  SYSOUT=*\n"
    "//SYSUT1   DD  *\n"
    "HELLO FROM MAINFRAME-MCP - RUNG 1 VERIFICATION\n"
    "/*\n"
    "//SYSUT2   DD  SYSOUT=*\n"
)
_NEEDLE = "HELLO FROM MAINFRAME-MCP"


def step(label: str) -> None:
    print(f"\n--- {label} ---")


def _phase(rt) -> None:
    print(f"  [state] establish={rt.session._phase_state!r} login={rt.session._login_state!r}")


def main() -> int:
    print("=== Rung 1 end-to-end ===")

    step("1) connect")
    conn = session_tools.connect()
    print("CONNECT:", conn.splitlines()[0] if conn else "")
    rt = get_runtime()
    _phase(rt)

    step("1) login ADCDC")
    out = session_tools.login("ADCDC")
    print("LOGIN:", out.splitlines()[0] if out else "")
    _phase(rt)
    if out.startswith("ERROR"):
        print("STOP: login failed.")
        try:
            print("DISC:", session_tools.disconnect())
        except Exception as e:
            print("disconnect raised:", e)
        return 2
    # Did the Hercules-banner reconnect fire? The phase-state log above
    # shows hercules-banner-detected → reconnect → adcd-logon if it did.

    # Pre-step: clean up the orphan left by the previous Rung-1 attempt
    # (ADCDC.MCPTEST.J161103) via the plugin's own delete paths — proves
    # delete_member + verified PDS delete. Best-effort: skip if absent.
    step("1b) cleanup prior orphan ADCDC.MCPTEST.J161103 (delete path)")
    orphan_pds = "ADCDC.MCPTEST.J161103"
    orphan_mem = f"{orphan_pds}(HELLOW)"
    d1 = write_tools.delete_member(orphan_mem, "none")
    print("  delete_member:", d1.splitlines()[0] if d1 else "")
    m = re.search(r"token: (\S+)", d1)
    if d1.startswith("CONFIRM:") and m:
        d2 = write_tools.delete_member(orphan_mem, m.group(1))
        print("  delete_member apply:", d2.splitlines()[0] if d2 else "")
    elif d1.startswith("ERROR"):
        print("  (orphan member already gone)")
    # Drop the orphan PDS shell (verified).
    if not dataset_tools.get_dataset_info(orphan_pds).startswith("ERROR"):
        print("  orphan PDS cleanup:", cleanup_pds_verified(rt, orphan_pds))

    pds = make_run_pds_name(rt.session.userid)
    step(f"2) allocate run-unique PDS {pds}")
    if not bootstrap_pds(rt, pds):
        print("STOP: PDS allocation failed.")
        session_tools.disconnect()
        return 3

    member = f"{pds}(HELLOW)"
    step(f"3) create_member {member} (CONFIRM tier)")
    r1 = write_tools.create_member(member, _JCL, "rung1 hello world IEBGENER")
    print(r1)
    if not r1.startswith("CONFIRM:"):
        print("STOP: expected CONFIRM tier from create_member.")
        cleanup_pds_verified(rt, pds)
        session_tools.disconnect()
        return 3
    m = re.search(r"token: (\S+)", r1)
    token = m.group(1) if m else None
    print(f"  parsed token: {token}")
    if not token:
        print("STOP: no CONFIRM token parsed.")
        cleanup_pds_verified(rt, pds)
        session_tools.disconnect()
        return 3

    step("3) confirm_change (apply)")
    r2 = write_tools.confirm_change(token)
    print(r2[:300])
    if not r2.startswith("OK"):
        print("STOP: confirm_change did not apply.")
        cleanup_pds_verified(rt, pds)
        session_tools.disconnect()
        return 3

    step("4) submit_jcl")
    s = job_tools.submit_jcl(member)
    print(s[:300])
    if not s.startswith("OK:"):
        print("STOP: submit_jcl failed.")
        cleanup_pds_verified(rt, pds)
        session_tools.disconnect()
        return 3
    job_id = None
    for line in s.splitlines():
        if line.startswith("job_id:"):
            job_id = line.split(":", 1)[1].strip()
            break
    print(f"  job_id: {job_id}")
    if not job_id:
        print("STOP: no job_id parsed.")
        cleanup_pds_verified(rt, pds)
        session_tools.disconnect()
        return 3

    step("5) check_job poll to completion")
    final = ""
    for i in range(20):  # ~40s
        final = job_tools.check_job(job_id)
        print(f"  t+{i*2}s: {final}")
        if any(t in final for t in ("ON OUTPUT QUEUE", "NOT FOUND")):
            break
        time.sleep(2.0)
    print(f"  final state: {final}")

    step("6) fetch_sysout")
    fs = job_tools.fetch_sysout(job_id)
    hdr = fs.splitlines()[0] if fs else ""
    print(f"  header: {hdr}")
    needle_seen = _NEEDLE in fs
    print(f"  '{_NEEDLE}' present in output: {needle_seen}")
    # Show the lines around the needle (SYSUT2 section).
    if needle_seen:
        lines = fs.splitlines()
        for idx, ln in enumerate(lines):
            if _NEEDLE in ln:
                lo = max(0, idx - 3)
                hi = min(len(lines), idx + 4)
                print("  --- SYSUT2 excerpt ---")
                for j in range(lo, hi):
                    print("   ", lines[j])
                break
    else:
        print("  --- full spool (needle not found) ---")
        print(fs[:1500])

    step("7) cleanup + disconnect")
    cleaned = cleanup_pds_verified(rt, pds)
    print(f"  cleanup confirmed: {cleaned}")
    disc = session_tools.disconnect()
    print(f"  DISC: {disc}")

    ok = (
        r2.startswith("OK")
        and s.startswith("OK:")
        and any(t in final for t in ("ON OUTPUT QUEUE", "NOT FOUND"))
        and needle_seen
    )
    print("\n=== Rung 1 result ===")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
