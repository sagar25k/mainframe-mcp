"""Phase 3 write-failure diagnosis via plugin's own tools.

Per user direction: use existing read tools first. No manual JCL submit
from Vista.

Items run:
  1. get_dataset_info('ADCDC.MCPTEST.SOURCE')   — DCB / state of PDS
  2. list_members('ADCDC.MCPTEST.SOURCE')        — confirm NEWMEM1 absent
  3. read_member of any existing member          — proves READ access
  4. Submit a fresh test job + poll status immediately + fetch spool
     before JES2 purges. Captures full IEBGENER SYSPRINT.
  5. Same as 4 but with TYPRUN=HOLD on job card so spool absolutely
     can't purge.
"""
from __future__ import annotations

import sys
import time

from mainframe_mcp.core.jcl_writer import JclWriter, make_jobname
from mainframe_mcp.runtime import get_runtime
from mainframe_mcp.tools import dataset_tools, session_tools


TARGET_PDS = "ADCDC.MCPTEST.SOURCE"


def step(label: str, body: str = "") -> None:
    print(f"\n--- {label} ---")
    if body:
        print(body)


def main() -> int:
    print("=== Phase 3 write-failure diagnosis ===")
    step("connect", session_tools.connect()[:120])
    out = session_tools.login("ADCDC")
    step("login", out[:200])
    if out.startswith("ERROR"):
        return 2

    rt = get_runtime()

    # 1) get_dataset_info
    step("1) get_dataset_info(ADCDC.MCPTEST.SOURCE)")
    print(dataset_tools.get_dataset_info(TARGET_PDS))

    # 2) list_members
    step("2) list_members(ADCDC.MCPTEST.SOURCE)")
    members_out = dataset_tools.list_members(TARGET_PDS)
    print(members_out)
    member_lines = [l for l in members_out.splitlines() if l and not l.startswith("transport")]
    have_members = len(member_lines) > 0 and not members_out.startswith("(no members")

    # 3) read_member of first existing member, if any
    step("3) read_member of first existing member (READ access probe)")
    if have_members:
        first = member_lines[0].split()[0]
        print(f"probing {TARGET_PDS}({first})...")
        text = dataset_tools.read_member(f"{TARGET_PDS}({first})")
        if text.startswith("ERROR"):
            print(f"READ failed: {text[:200]}")
        else:
            print(f"READ OK ({len(text)} chars)")
    else:
        print("(skipped — no members to read; READ access unconfirmed via this path)")

    # 4) Submit + immediately poll + fetch (race the purge)
    step("4) submit fresh test job + poll + fetch spool (MSGCLASS=H)")
    jobname = make_jobname()
    jcl_normal = "\n".join([
        f"//{jobname} JOB MSGCLASS=H",
        "//STEP1    EXEC PGM=IEBGENER",
        "//SYSPRINT DD  SYSOUT=*",
        "//SYSIN    DD  DUMMY",
        "//SYSUT1   DD  DATA,DLM=$$",
        "//DIAGMEM  JOB MSGCLASS=H",
        "//S1       EXEC PGM=IEFBR14",
        "//",
        "$$",
        f"//SYSUT2   DD  DSN={TARGET_PDS}(DIAGMEM),DISP=SHR",
        "//",
    ]) + "\n"
    writer = JclWriter(rt.session, rt.cfg, rt.datasets._ispf._ensure_at_tso_ready)
    try:
        jobid = writer.submit_jcl(jcl_normal)
        print(f"submitted jobid={jobid}")
    except Exception as e:
        print(f"submit failed: {e}")
        jobid = None

    if jobid:
        # Poll FAST — try to grab spool before purge.
        for i in range(8):
            time.sleep(0.5)
            s = writer.status(jobid)
            print(f"  t+{i*0.5:.1f}s status={s}")
            if s in ("ON OUTPUT QUEUE", "NOT FOUND"):
                break
        result = writer.fetch_output(jobid)
        print(f"--- spool (rc={result.rc} abend={result.abend} len={len(result.text)}) ---")
        print(result.text[:3000])
        # Don't purge — let user inspect via SDSF if needed
        # writer.purge_output(jobid)

    # 5) Submit with TYPRUN=HOLD so JES2 can't auto-purge
    step("5) submit with TYPRUN=HOLD (forces held output)")
    jobname2 = make_jobname()
    jcl_hold = "\n".join([
        f"//{jobname2} JOB MSGCLASS=H,TYPRUN=HOLD",
        "//STEP1    EXEC PGM=IEBGENER",
        "//SYSPRINT DD  SYSOUT=*",
        "//SYSIN    DD  DUMMY",
        "//SYSUT1   DD  DATA,DLM=$$",
        "//DIAGMEM2 JOB MSGCLASS=H",
        "//S1       EXEC PGM=IEFBR14",
        "//",
        "$$",
        f"//SYSUT2   DD  DSN={TARGET_PDS}(DIAGM2),DISP=SHR",
        "//",
    ]) + "\n"
    try:
        jobid2 = writer.submit_jcl(jcl_hold)
        print(f"submitted jobid2={jobid2}")
    except Exception as e:
        print(f"submit2 failed: {e}")
        jobid2 = None

    if jobid2:
        # TYPRUN=HOLD means job sits on INPUT queue waiting for release.
        # We may not see it run. STATUS will say ON HOLD.
        for i in range(4):
            time.sleep(1.0)
            s = writer.status(jobid2)
            print(f"  t+{i+1}s status={s}")

    # Re-probe list_members for either member name
    step("post-test: list_members")
    print(dataset_tools.list_members(TARGET_PDS))

    step("disconnect", session_tools.disconnect())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
