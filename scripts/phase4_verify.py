"""Phase 4 acceptance sweep — job submission and monitoring tools end-to-end.

README §8 Phase 4 acceptance, expanded into a 12-case live sweep against
ADCD z/OS 1.10 at 147.93.154.32:23 as userid ADCDC. Mirrors the
phase3_verify.py shape: bootstrap test fixtures via IEBUPDTE, run cases,
report per-case pass/fail with evidence, cleanup at end.

Test members allocated under a RUN-UNIQUE PDS (RECFM=FB LRECL=80):
``<userid>.MCPTEST.J<HHMMSS>``. The run-unique name avoids the
cross-run residue documented in README §14.9 — a crashed prior run
cannot leave a half-populated fixed-name PDS that confuses
IEBUPDTE PARM=NEW. Cleanup at end is RC-verified (read-back probe
confirms deletion), not fire-and-forget.

  HELLO   - trivial happy-path IEFBR14 job
  BADJCL  - invalid keyword (TIMR=BOGUS) - JCL ERROR but no abend
  ABEND   - PGM=NOTHING - S806 program-not-found abend
  SLOW    - TYPRUN=HOLD - sits on input queue for cancel test

Run with MAINFRAME_MODE=WRITE.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from mainframe_mcp.core.jcl_writer import JclWriter, make_jobname
from mainframe_mcp.runtime import get_runtime
from mainframe_mcp.tools import (
    dataset_tools,
    job_tools,
    session_tools,
    write_tools,
)


def make_run_pds_name(userid: str, when: float | None = None) -> str:
    """Run-unique test PDS name: ``<userid>.MCPTEST.J<HHMMSS>``.

    Each verify run gets its own PDS so a crashed or interrupted prior
    run cannot leave residue that confuses bootstrap (README §14.9).
    The ``J<HHMMSS>`` qualifier is 7 chars (<= 8, starts with a letter)
    — a valid z/OS dataset qualifier. Two runs in the same wall-clock
    second would collide, but live verify runs are minutes apart.

    Args:
        userid: HLQ for the dataset (the submitter's userid).
        when: optional epoch seconds (for deterministic tests); defaults
            to the current time.
    """
    import time as _t

    hlq = (userid or "").strip().upper() or "ADCDC"
    secs = when if when is not None else _t.time()
    hhmmss = _t.strftime("%H%M%S", _t.localtime(secs))
    return f"{hlq}.MCPTEST.J{hhmmss}"


def step(label: str, body: str = "") -> None:
    print(f"\n--- {label} ---")
    if body:
        print(body)


def expect(label: str, condition: bool, detail: str = "") -> bool:
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {label}{(': ' + detail) if detail else ''}")
    return condition


# ── A) READ-mode gate ──────────────────────────────────────────────────────


def check_read_mode_gate() -> bool:
    """Spawn write_server with MAINFRAME_MODE=READ; expect exit 2.

    submit_jcl + cancel_job are only registered on write_server. In READ mode
    write_server refuses to start, so the tools simply aren't reachable —
    that's the gate Phase 4 case 1 is asserting.
    """
    env = os.environ.copy()
    env["MAINFRAME_MODE"] = "READ"
    proc = subprocess.run(
        [sys.executable, "-m", "mainframe_mcp.servers.write_server", "--allow-writes"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return (
        proc.returncode == 2
        and "REFUSED" in proc.stderr
        and "WRITE" in proc.stderr.upper()
    )


# ── bootstrap test PDS + JCL members ──────────────────────────────────────


def bootstrap_pds(rt, pds: str) -> bool:
    """Allocate the run-unique PDS via IEFBR14. The name is fresh per
    run, so the 'already exists' branch should essentially never fire —
    if it does, a residue from a same-second prior run exists and we
    proceed (the IEBUPDTE PARM=NEW step will surface any conflict)."""
    info = dataset_tools.get_dataset_info(pds)
    if not info.startswith("ERROR"):
        print(f"  {pds} already exists (unexpected for a run-unique name); proceeding.")
        return True

    jobname = make_jobname(userid=rt.session.userid)
    jcl = "\n".join([
        f"//{jobname} JOB MSGCLASS=H",
        "//STEP1    EXEC PGM=IEFBR14",
        f"//DD1      DD DSN={pds},",
        "//            DISP=(NEW,CATLG,DELETE),",
        "//            UNIT=SYSDA,SPACE=(TRK,(5,5,10)),",
        "//            DCB=(RECFM=FB,LRECL=80,BLKSIZE=8000,DSORG=PO)",
        "//",
    ]) + "\n"
    print(f"  allocating {pds} via IEFBR14...")
    writer = JclWriter(rt.session, rt.cfg, rt.datasets._ispf._ensure_at_tso_ready)
    jobid = writer.submit_jcl(jcl)
    print(f"  jobid={jobid}")
    writer.wait_for_completion(jobid, timeout=60.0)
    result = writer.fetch_output(jobid)
    writer.purge_output(jobid)
    info = dataset_tools.get_dataset_info(pds)
    if info.startswith("ERROR"):
        print(f"  POST-SUBMIT VERIFY FAIL: {info[:200]}")
        print(f"  spool tail:\n{result.text[-800:]}")
        return False
    print("  POST-SUBMIT VERIFY OK")
    return True


# Member contents. Each ends with one literal newline; IEBUPDTE preserves
# the line breaks. Empty PGM= triggers JCL ERROR (case 8). PGM=NOTHING
# triggers S806 program-not-found abend (case 9). TYPRUN=HOLD parks the
# job on the input queue so cancel_job has something to cancel (case 11).
# ADCD's JES2 RACF rule requires JOB-card jobnames to begin with the
# submitter's userid (IKJ56328I REJECTED — JOBNAME MUST START WITH YOUR
# USERID). The inner JOB-card names must therefore be ADCDC-prefixed
# even though the member names below are arbitrary aliases.
_MEMBERS: dict[str, str] = {
    "HELLO": (
        "//ADCDCH   JOB MSGCLASS=H\n"
        "//STEP1    EXEC PGM=IEFBR14\n"
        "//\n"
    ),
    "BADJCL": (
        "//ADCDCB   JOB MSGCLASS=H\n"
        "//STEP1    EXEC PGM=IEFBR14,TIMR=BOGUS\n"
        "//\n"
    ),
    "ABEND": (
        "//ADCDCA   JOB MSGCLASS=H\n"
        "//STEP1    EXEC PGM=NOTHING\n"
        "//\n"
    ),
    "SLOW": (
        "//ADCDCS   JOB MSGCLASS=H,TYPRUN=HOLD\n"
        "//STEP1    EXEC PGM=IEFBR14\n"
        "//\n"
    ),
}


def bootstrap_members(rt, pds: str) -> bool:
    """Write four test JCL members into ``pds`` in a single IEBUPDTE submit.

    IEBGENER + DLM=$$ confuses ADCD's JES2 reader when the inline data
    contains TYPRUN=HOLD (the reader appears to honor it on the
    wrapper job itself, even though DLM should be active). IEBUPDTE
    uses ``./ ADD NAME=`` control cards that don't collide with JES2's
    `//` JCL parsing — safer for JCL-as-data.
    """
    # Build one SYSIN stream with ./ ADD blocks for each member.
    # IEBUPDTE auto-numbers added lines via ./ NUMBER NEW1=10,INCR=10 so
    # callers don't have to put sequence numbers in cols 73-80.
    sysin_lines: list[str] = []
    for name, content in _MEMBERS.items():
        sysin_lines.append(f"./ ADD NAME={name},LIST=ALL")
        sysin_lines.append("./ NUMBER NEW1=10,INCR=10")
        for line in content.splitlines():
            sysin_lines.append(line)

    jobname = make_jobname(userid=rt.session.userid)
    jcl = "\n".join([
        f"//{jobname} JOB MSGCLASS=H",
        "//STEP1    EXEC PGM=IEBUPDTE,PARM=NEW",
        "//SYSPRINT DD  SYSOUT=*",
        f"//SYSUT2   DD  DSN={pds},DISP=SHR",
        "//SYSIN    DD  DATA,DLM=##",
        *sysin_lines,
        "##",
        "//",
    ]) + "\n"
    print(f"  IEBUPDTE bootstrap: 4 members into {pds} ({jobname})")
    writer = JclWriter(rt.session, rt.cfg, rt.datasets._ispf._ensure_at_tso_ready)
    try:
        jobid = writer.submit_jcl(jcl)
        print(f"  jobid={jobid}")
        writer.wait_for_completion(jobid, timeout=60.0)
        result = writer.fetch_output(jobid)
        writer.purge_output(jobid)
        print(f"  rc={result.rc} abend={result.abend}")
    except Exception as e:
        print(f"  IEBUPDTE submit raised: {e}")
        # Continue to verify — the job may have run despite our trouble parsing.

    # Verify every member is present.
    missing: list[str] = []
    for name in _MEMBERS:
        target = f"{pds}({name})"
        if not rt.datasets.member_exists(target):
            missing.append(name)
    if missing:
        print(f"  POST-SUBMIT VERIFY FAIL — missing: {missing}")
        return False
    print(f"  POST-SUBMIT VERIFY OK ({len(_MEMBERS)} members present)")
    return True


def pds_deletion_confirmed(info_probe, pds: str) -> bool:
    """True if ``info_probe(pds)`` reports the dataset is gone.

    ``get_dataset_info`` returns a string starting with ``ERROR`` when
    the dataset is not found/cataloged. Extracted as a standalone
    predicate so the RC-verified cleanup path is unit-testable with a
    mock probe (no host required).
    """
    return info_probe(pds).startswith("ERROR")


def cleanup_pds_verified(rt, pds: str) -> bool:
    """Delete ``pds`` and CONFIRM the deletion via a read-back probe.

    Submits IEFBR14 with DISP=(OLD,DELETE,DELETE), then checks
    ``get_dataset_info`` reports the dataset gone. Returns True only on
    confirmed deletion. On failure (submit raised, or the dataset is
    still cataloged afterward) prints a WARNING naming the PDS so it can
    be cleaned manually, and returns False — never silently assumes
    success.
    """
    jobname = make_jobname(userid=rt.session.userid)
    jcl = "\n".join([
        f"//{jobname} JOB MSGCLASS=H",
        "//STEP1    EXEC PGM=IEFBR14",
        f"//DD1      DD DSN={pds},",
        "//            DISP=(OLD,DELETE,DELETE)",
        "//",
    ]) + "\n"
    writer = JclWriter(rt.session, rt.cfg, rt.datasets._ispf._ensure_at_tso_ready)
    try:
        jobid = writer.submit_jcl(jcl)
        writer.wait_for_completion(jobid, timeout=30.0)
        writer.purge_output(jobid)
    except Exception as e:
        print(f"  (cleanup submit raised {e})")

    # Let the catalog settle, then confirm deletion via read-back.
    time.sleep(2.0)
    if pds_deletion_confirmed(dataset_tools.get_dataset_info, pds):
        print(f"  CLEANUP VERIFIED: {pds} deleted.")
        return True
    print(f"  WARNING: could not confirm deletion of {pds}; manual cleanup may be needed.")
    return False


# ── audit + git helpers ───────────────────────────────────────────────────


def audit_count(rt, tool_name: str | None = None) -> int:
    conn = sqlite3.connect(rt.cfg.safety.audit_log_path)
    try:
        if tool_name:
            row = conn.execute("SELECT COUNT(*) FROM audit WHERE tool_name=?", (tool_name,)).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM audit").fetchone()
        return int(row[0])
    finally:
        conn.close()


def git_head_sha(rt) -> str:
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(rt.git.workspace),
        capture_output=True, text=True,
    ).stdout.strip()
    return out


# ── main sweep ────────────────────────────────────────────────────────────


def _extract_job_id(submit_out: str) -> str | None:
    for line in submit_out.splitlines():
        if line.startswith("job_id:"):
            return line.split(":", 1)[1].strip()
    return None


def _extract_confirm_token(out: str) -> str | None:
    import re
    m = re.search(r"token: (\S+)", out)
    return m.group(1) if m else None


def main() -> int:
    print("=== Phase 4 acceptance sweep ===")

    # Case 1) READ-mode gate (subprocess; counter-safe)
    step("1) submit_jcl unreachable in READ mode (write_server gate)")
    c1 = check_read_mode_gate()
    expect("write_server exits 2 + REFUSED in READ mode", c1)
    if not c1:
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

    # Run-unique PDS: no residue from prior runs (README §14.9), so no
    # pre-cleanup dance is needed — the name is guaranteed fresh.
    pds = make_run_pds_name(rt.session.userid)
    print(f"  run-unique test PDS: {pds}")

    step(f"bootstrap {pds}")
    if not bootstrap_pds(rt, pds):
        session_tools.disconnect()
        return 3

    step("bootstrap JCL members (HELLO / BADJCL / ABEND / SLOW)")
    if not bootstrap_members(rt, pds):
        cleanup_pds_verified(rt, pds)
        session_tools.disconnect()
        return 3

    # Capture audit + git state AFTER bootstrap, BEFORE Phase 4 sweep
    pre_sweep_audit = audit_count(rt)
    pre_sweep_head = git_head_sha(rt)
    print(f"  pre-sweep audit rows: {pre_sweep_audit}")
    print(f"  pre-sweep git HEAD:   {pre_sweep_head[:12]}")

    results: list[bool] = []

    # ── Case 2: submit_jcl happy path ────────────────────────────────────
    step("2) submit_jcl HELLO")
    a_before = audit_count(rt, "submit_jcl")
    out = job_tools.submit_jcl(f"{pds}(HELLO)")
    print(out[:300])
    hello_job = _extract_job_id(out)
    results.append(expect("submit_jcl returns OK + job_id", out.startswith("OK:") and hello_job is not None,
                          f"job_id={hello_job}"))
    a_after = audit_count(rt, "submit_jcl")
    results.append(expect("submit_jcl audit row recorded", a_after == a_before + 1,
                          f"{a_before} -> {a_after}"))

    # ── Case 3: check_job within 30s ─────────────────────────────────────
    step("3) check_job(hello_job) within 30s — expect EXECUTING or ON OUTPUT QUEUE")
    seen_states: list[str] = []
    for i in range(15):  # ~30s
        if hello_job is None:
            break
        cj = job_tools.check_job(hello_job)
        seen_states.append(cj)
        if any(t in cj for t in ("EXECUTING", "ON OUTPUT QUEUE", "NOT FOUND")):
            break
        time.sleep(2.0)
    last_state = seen_states[-1] if seen_states else "(none)"
    print(f"  states observed: {seen_states[:5]}{'...' if len(seen_states)>5 else ''}")
    results.append(expect(
        "check_job returns recognised state",
        any(t in last_state for t in ("EXECUTING", "ON OUTPUT QUEUE", "NOT FOUND")),
        last_state,
    ))

    # ── Case 4: final state after job ends ───────────────────────────────
    step("4) wait for HELLO to reach ON OUTPUT QUEUE / NOT FOUND, then check_job")
    for _ in range(15):
        if hello_job is None:
            break
        cj = job_tools.check_job(hello_job)
        if any(t in cj for t in ("ON OUTPUT QUEUE", "NOT FOUND")):
            break
        time.sleep(2.0)
    print(f"  final state: {cj[:120]}")
    results.append(expect(
        "final state is terminal (OUTPUT QUEUE or NOT FOUND)",
        any(t in cj for t in ("ON OUTPUT QUEUE", "NOT FOUND")),
        cj[:80],
    ))

    # ── Case 5: check_job("last") resolves via deque ─────────────────────
    step("5) check_job('last')")
    cj_last = job_tools.check_job("last")
    print(cj_last[:120])
    results.append(expect(
        "'last' resolves to most-recent job id",
        hello_job is not None and (hello_job in cj_last or "NOT FOUND" in cj_last),
        cj_last[:80],
    ))

    # ── Case 6: list_my_jobs ─────────────────────────────────────────────
    step("6) list_my_jobs")
    lj = job_tools.list_my_jobs()
    print(lj[:300])
    results.append(expect(
        "list_my_jobs returns at least one row OR clean empty marker",
        ("job(s) on queue" in lj) or ("(no jobs on queue)" in lj),
        lj.splitlines()[0] if lj else "",
    ))

    # ── Case 7: fetch_sysout HELLO ───────────────────────────────────────
    step("7) fetch_sysout(hello_job) — positive proof of clean execution")
    if hello_job is None:
        results.append(expect("hello_job present", False))
    else:
        fs = job_tools.fetch_sysout(hello_job)
        print(fs[:600])
        hdr = fs.splitlines()[0] if fs else ""
        body = fs[len(hdr):]
        body_upper = body.upper()
        # Positive proof the job actually ran cleanly. Require IEF142I
        # (step-was-executed) AND COND CODE 0000 (or RC=0 line). Absence
        # of error markers is NOT sufficient — a job that JES rejected
        # without ever running also has "no errors" in its (empty) spool.
        step_executed = "IEF142I" in body_upper
        clean_rc = (
            "COND CODE 0000" in body_upper
            or " RC=0 " in body_upper
            or " RC=0\n" in body_upper
        )
        results.append(expect(
            "spool body proves step was executed (IEF142I)",
            step_executed,
            f"IEF142I seen: {step_executed}",
        ))
        results.append(expect(
            "spool body shows clean RC (COND CODE 0000)",
            clean_rc,
            f"clean_rc seen: {clean_rc}",
        ))
        results.append(expect(
            "no ABEND DETECTED marker on clean job",
            "ABEND DETECTED" not in fs,
        ))

    # ── Case 8: submit BADJCL + fetch_sysout ─────────────────────────────
    step("8) submit BADJCL → fetch_sysout shows JCL error, no abend flag")
    out = job_tools.submit_jcl(f"{pds}(BADJCL)")
    print(out[:200])
    bad_job = _extract_job_id(out)
    if bad_job is None:
        # submit_jcl itself rejected this with JCL ERROR before JES accepted it
        # That's still acceptable evidence of JCL-rejection handling — but the
        # README criterion is "fetching SYSOUT of a failed compile shows the
        # error messages". So we want a job_id and a spool.
        results.append(expect("BADJCL job_id obtained", False, out[:120]))
    else:
        # Wait briefly then fetch
        for _ in range(15):
            cj = job_tools.check_job(bad_job)
            if any(t in cj for t in ("ON OUTPUT QUEUE", "NOT FOUND")):
                break
            time.sleep(2.0)
        fs = job_tools.fetch_sysout(bad_job)
        print(fs[:500])
        hdr = fs.splitlines()[0] if fs else ""
        body = fs[len(hdr):].upper()
        jcl_error_seen = (
            "JCL ERROR" in body
            or "IEFC" in body                  # IEFC… messages
            or "JOB NOT RUN" in body
            or "$HASP165" in body and "JCL ERROR" in body
            or "INVALID KEYWORD" in body
            or "UNIDENTIFIED" in body
        )
        results.append(expect(
            "spool contains JCL-error evidence",
            jcl_error_seen,
            f"markers_seen={jcl_error_seen}",
        ))
        results.append(expect(
            "no abend flag on JCL error (errors != abends)",
            "ABEND DETECTED" not in fs,
            hdr[:120],
        ))

    # ── Case 9: ABEND triggers detect_abend + lockout ────────────────────
    step("9) submit ABEND → fetch_sysout sets abend lockout")
    out = job_tools.submit_jcl(f"{pds}(ABEND)")
    print(out[:200])
    ab_job = _extract_job_id(out)
    if ab_job is None:
        results.append(expect("ABEND job_id obtained", False, out[:120]))
    else:
        for _ in range(15):
            cj = job_tools.check_job(ab_job)
            if any(t in cj for t in ("ON OUTPUT QUEUE", "NOT FOUND")):
                break
            time.sleep(2.0)
        fs = job_tools.fetch_sysout(ab_job)
        print(fs[:600])
        hdr = fs.splitlines()[0] if fs else ""
        # ABEND test must trigger on a REAL abend code (S806 from
        # PGM=NOTHING, or any other S/U code), not the literal word
        # "ABEND" lingering in screen scrollback. Assert the header
        # surfaces a real S/U code OR the parsed abend field is set.
        import re as _re
        real_code = bool(_re.search(r"abend=(S[0-9A-F]{3}|U\d{4})", hdr))
        if not real_code:
            # Fall back to body scan for the canonical S806 / Sxxx codes.
            real_code = bool(_re.search(r"\b(S[0-9A-F]{3}|U\d{4})\b", fs))
        results.append(expect(
            "fetch_sysout shows a real S/U abend code (not just 'ABEND' word)",
            real_code,
            hdr[:120],
        ))
        results.append(expect(
            "fetch_sysout header marks ABEND DETECTED",
            "ABEND DETECTED" in fs,
        ))
        results.append(expect(
            "abend_state tripped after fetch_sysout",
            rt.abend_state.remaining > 0,
            f"remaining={rt.abend_state.remaining}",
        ))

    # ── Case 10: subsequent submit_jcl is refused while lockout active ───
    step("10) submit_jcl while abend lockout active → REFUSED")
    out = job_tools.submit_jcl(f"{pds}(HELLO)")
    print(out[:200])
    results.append(expect(
        "tool_wrapper refuses with abend-lockout message",
        ("abend lockout active" in out) or out.startswith("REFUSED"),
        out[:120],
    ))

    # Clear lockout for the remaining cases.
    rt.abend_state.clear()
    print(f"  abend_state.clear() → remaining={rt.abend_state.remaining}")

    # ── Case 11: cancel_job on a TYPRUN=HOLD job ─────────────────────────
    step("11) submit SLOW (TYPRUN=HOLD) → cancel_job CONFIRM → cancel_job apply")
    out = job_tools.submit_jcl(f"{pds}(SLOW)")
    print(out[:200])
    slow_job = _extract_job_id(out)
    if slow_job is None:
        results.append(expect("SLOW job_id obtained", False, out[:120]))
    else:
        # cancel_job with bogus token → CONFIRM + token
        c_first = job_tools.cancel_job(slow_job, "none")
        print(c_first[:300])
        token = _extract_confirm_token(c_first)
        results.append(expect(
            "cancel_job first call returns CONFIRM token",
            c_first.startswith("CONFIRM:") and token is not None,
        ))
        if token:
            c_apply = job_tools.cancel_job(slow_job, token)
            print(c_apply[:200])
            results.append(expect(
                "cancel_job with token returns OK: cancel issued",
                c_apply.startswith("OK: cancel issued"),
                c_apply[:120],
            ))
            # Verify status moves to NOT FOUND (or remains cancelled)
            time.sleep(2.0)
            cj_after = job_tools.check_job(slow_job)
            print(f"  post-cancel state: {cj_after[:120]}")
            results.append(expect(
                "post-cancel state is NOT FOUND or terminal",
                "NOT FOUND" in cj_after or "ON OUTPUT QUEUE" in cj_after,
                cj_after[:120],
            ))
        else:
            results.append(expect("token captured for apply call", False))

    # ── Case 12: end-of-suite invariants ─────────────────────────────────
    step("12) end-of-suite invariants")
    post_sweep_head = git_head_sha(rt)
    post_sweep_audit = audit_count(rt)
    print(f"  pre  HEAD={pre_sweep_head[:12]} audit_rows={pre_sweep_audit}")
    print(f"  post HEAD={post_sweep_head[:12]} audit_rows={post_sweep_audit}")
    results.append(expect(
        "git workspace HEAD unchanged (job_tools are not file-writing)",
        post_sweep_head == pre_sweep_head,
        f"pre={pre_sweep_head[:12]} post={post_sweep_head[:12]}",
    ))
    results.append(expect(
        "audit log grew (every tool call recorded)",
        post_sweep_audit > pre_sweep_audit,
        f"+{post_sweep_audit - pre_sweep_audit} rows",
    ))

    # ── cleanup ───────────────────────────────────────────────────────────
    step(f"cleanup: delete {pds} (RC-verified)")
    cleanup_ok = cleanup_pds_verified(rt, pds)
    if not cleanup_ok:
        print(f"  NOTE: {pds} may persist; clean it manually if so.")
    rt.abend_state.clear()  # be sure nothing carries to subsequent runs
    step("disconnect", session_tools.disconnect())

    print("\n=== Phase 4 sweep result ===")
    passed = sum(1 for r in results if r)
    total = len(results)
    print(f"{passed}/{total} checks passed")
    return 0 if passed == total else 3


if __name__ == "__main__":
    raise SystemExit(main())
