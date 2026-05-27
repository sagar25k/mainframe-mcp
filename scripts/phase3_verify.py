"""Phase 3 acceptance sweep — write tools end-to-end.

README §8 Phase 3 criteria (mapped to runnable checks):

  A. READ-mode session refuses to load write tools (gate check).
  B. SYS1.* writes refused with PermissionDenied.
  C. create_member returns CONFIRM token; confirm_change applies it.
  D. edit_member whitespace-only diff is AUTO (no token).
  E. edit_member logic diff returns CONFIRM token; confirm applies.
  F. Workspace git history has one Claude commit per applied change.

Bootstrap: allocate ADCDC.MCPTEST.SOURCE via direct JCL submission if
the test PDS doesn't already exist (cheaper than the runbook's wc3270
allocation step).

Cleanup at end: delete the test PDS so reruns start clean.

Run with MAINFRAME_MODE=WRITE. Single login. Stops on failure.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from mainframe_mcp.core.jcl_writer import JclWriter, make_jobname
from mainframe_mcp.runtime import get_runtime
from mainframe_mcp.tools import dataset_tools, session_tools, write_tools


TEST_PDS = "ADCDC.MCPTEST.SOURCE"


def step(label: str, body: str = "") -> None:
    print(f"\n--- {label} ---")
    if body:
        print(body)


def expect(label: str, condition: bool, detail: str = "") -> bool:
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {label}{(': ' + detail) if detail else ''}")
    return condition


# ── A) READ-mode gate ─────────────────────────────────────────────────────


def check_read_mode_gate() -> bool:
    """Spawn write_server with MAINFRAME_MODE=READ; expect exit 2."""
    env = os.environ.copy()
    env["MAINFRAME_MODE"] = "READ"
    proc = subprocess.run(
        [sys.executable, "-m", "mainframe_mcp.servers.write_server", "--allow-writes"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    refused = (
        proc.returncode == 2
        and "REFUSED" in proc.stderr
        and "WRITE" in proc.stderr.upper()
    )
    return refused


# ── bootstrap test PDS ────────────────────────────────────────────────────


def bootstrap_test_pds(rt) -> bool:
    """Ensure ADCDC.MCPTEST.SOURCE exists; allocate via IEFBR14 if not.

    Uses get_dataset_info (not substring-match on list_datasets) to avoid
    the false-positive when list_datasets returns 'no datasets match
    <name>' — that error string contains <name> as a substring.
    """
    info = dataset_tools.get_dataset_info("ADCDC.MCPTEST.SOURCE")
    if not info.startswith("ERROR"):
        print("  PDS already exists; skipping allocation.")
        return True

    jobname = make_jobname(userid=rt.session.userid)  # ADCDC-prefixed
    jcl = "\n".join(
        [
            f"//{jobname} JOB MSGCLASS=H",
            "//STEP1    EXEC PGM=IEFBR14",
            "//DD1      DD DSN=ADCDC.MCPTEST.SOURCE,",
            "//            DISP=(NEW,CATLG,DELETE),",
            "//            UNIT=SYSDA,SPACE=(TRK,(5,5,10)),",
            "//            DCB=(RECFM=FB,LRECL=80,BLKSIZE=8000,DSORG=PO)",
            "//",
        ]
    ) + "\n"
    print("  allocating ADCDC.MCPTEST.SOURCE via IEFBR14...")
    writer = JclWriter(rt.session, rt.cfg, rt.datasets._ispf._ensure_at_tso_ready)
    jobid = writer.submit_jcl(jcl)
    print(f"  jobid={jobid}")
    status = writer.wait_for_completion(jobid, timeout=60.0)
    print(f"  status={status}")
    result = writer.fetch_output(jobid)
    writer.purge_output(jobid)
    print(f"  rc={result.rc}  abend={result.abend}")
    if result.abend or (result.rc is not None and result.rc != 0):
        print(f"  spool tail:\n{result.text[-1000:]}")
        return False
    # Post-submit verification: did the PDS actually appear?
    info = dataset_tools.get_dataset_info("ADCDC.MCPTEST.SOURCE")
    if info.startswith("ERROR"):
        print(f"  POST-SUBMIT VERIFY FAIL: {info[:200]}")
        print(f"  spool tail:\n{result.text[-800:]}")
        return False
    print(f"  POST-SUBMIT VERIFY OK: PDS now exists.")
    return True


def cleanup_test_pds(rt) -> None:
    """Delete the test PDS after the sweep so re-runs start clean."""
    jobname = make_jobname(userid=rt.session.userid)
    jcl = "\n".join(
        [
            f"//{jobname} JOB MSGCLASS=H",
            "//STEP1    EXEC PGM=IEFBR14",
            "//DD1      DD DSN=ADCDC.MCPTEST.SOURCE,",
            "//            DISP=(OLD,DELETE,DELETE)",
            "//",
        ]
    ) + "\n"
    writer = JclWriter(rt.session, rt.cfg, rt.datasets._ispf._ensure_at_tso_ready)
    try:
        jobid = writer.submit_jcl(jcl)
        writer.wait_for_completion(jobid, timeout=30.0)
        writer.purge_output(jobid)
    except Exception as e:
        print(f"  (cleanup raised {e}; ignore)")


# ── helper to consume CONFIRM token ──────────────────────────────────────


def _consume_confirm(out: str) -> str | None:
    import re

    m = re.search(r"token: (\S+)", out)
    return m.group(1) if m else None


# ── main sweep ────────────────────────────────────────────────────────────


def main() -> int:
    print("=== Phase 3 acceptance sweep ===")

    # A) READ-mode gate (subprocess; counter-safe)
    step("A) write_server refuses to start in READ mode")
    a_ok = check_read_mode_gate()
    expect("write_server exits 2 + REFUSED in READ mode", a_ok)
    if not a_ok:
        print("STOP: gate check failed.")
        return 2

    # connect + login
    step("connect", session_tools.connect()[:120])
    login_out = session_tools.login("ADCDC")
    step("login(ADCDC)", login_out[:200])
    if login_out.startswith("ERROR"):
        print("STOP: login failed.")
        return 2

    rt = get_runtime()

    # bootstrap
    step("bootstrap ADCDC.MCPTEST.SOURCE")
    if not bootstrap_test_pds(rt):
        print("STOP: cannot allocate test PDS.")
        session_tools.disconnect()
        return 3

    results: list[bool] = []

    # B) SYS1.* refusal
    step("B) edit_member SYS1.PARMLIB(IEFSSN00) must REFUSE")
    out = write_tools.edit_member(
        "SYS1.PARMLIB(IEFSSN00)", "ignored\n", "phase3 forbidden test"
    )
    print(out[:200])
    results.append(expect("REFUSED with 'forbidden'", out.startswith("REFUSED") and "forbidden" in out))

    # C) create_member NEWMEM1
    step("C) create_member NEWMEM1 → CONFIRM → confirm_change")
    content_c = (
        "//NEWMEM1  JOB MSGCLASS=H\n"
        "//STEP1    EXEC PGM=IEFBR14\n"
        "//\n"
    )
    out = write_tools.create_member(
        "ADCDC.MCPTEST.SOURCE(NEWMEM1)", content_c, "phase3 case C create"
    )
    print(out[:400])
    results.append(expect("first call CONFIRM", out.startswith("CONFIRM:")))
    token = _consume_confirm(out)
    results.append(expect("token present", token is not None))
    if token:
        out2 = write_tools.confirm_change(token)
        print(out2[:200])
        results.append(expect("confirm OK", out2.startswith("OK: applied")))

    # D) whitespace-only AUTO
    step("D) edit_member whitespace-only AUTO")
    content_d = (
        "//NEWMEM1  JOB MSGCLASS=H\n"
        "//STEP1     EXEC PGM=IEFBR14\n"  # extra space inserted; only whitespace differs
        "//\n"
    )
    out = write_tools.edit_member(
        "ADCDC.MCPTEST.SOURCE(NEWMEM1)", content_d, "phase3 case D whitespace"
    )
    print(out[:300])
    results.append(expect("AUTO-applied (no token)", out.startswith("OK: auto-apply")))

    # E) logic CONFIRM
    step("E) edit_member logic → CONFIRM → confirm_change")
    content_e = (
        "//NEWMEM1  JOB MSGCLASS=H\n"
        "//STEP1    EXEC PGM=IEBGENER\n"  # logic: PGM=IEFBR14 → IEBGENER
        "//\n"
    )
    out = write_tools.edit_member(
        "ADCDC.MCPTEST.SOURCE(NEWMEM1)", content_e, "phase3 case E logic"
    )
    print(out[:400])
    results.append(expect("logic edit returns CONFIRM", out.startswith("CONFIRM:")))
    token = _consume_confirm(out)
    if token:
        out2 = write_tools.confirm_change(token)
        print(out2[:200])
        results.append(expect("confirm OK", out2.startswith("OK: applied")))

    # F) workspace git: one Claude commit per applied change
    step("F) workspace git history")
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=str(rt.git.workspace),
        capture_output=True, text=True,
    ).stdout
    claude_commits = [l for l in log.splitlines() if l.split(" ", 1)[1].startswith("Claude:")]
    print("git log workspace:")
    print(log)
    results.append(expect(
        "≥3 Claude commits (case C, D, E)", len(claude_commits) >= 3,
        f"found {len(claude_commits)}"
    ))

    # cleanup
    step("cleanup: delete ADCDC.MCPTEST.SOURCE")
    cleanup_test_pds(rt)

    step("disconnect", session_tools.disconnect())

    print("\n=== Phase 3 sweep result ===")
    passed = sum(1 for r in results if r)
    total = len(results)
    print(f"{passed}/{total} checks passed")
    return 0 if passed == total else 3


if __name__ == "__main__":
    raise SystemExit(main())
