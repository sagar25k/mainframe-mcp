"""Job submission and monitoring tools (Phase 4).

Five tools per README §8:

  submit_jcl(pds_member)            → WRITE-tier; consumes mainframe resources.
  check_job(job_id)                 → READ-tier.
  fetch_sysout(job_id, ddname)      → READ-tier; detects abends in spool.
  list_my_jobs()                    → READ-tier.
  cancel_job(job_id, confirm_token) → WRITE-tier; CONFIRM-required.

Tools that don't include "the last job" semantics accept the literal
``"last"`` placeholder for ``job_id`` — useful when the AI just submitted
a job in the same conversation and the user says "check the last job".
"""
from __future__ import annotations

from ..core.jcl_writer import JclSubmitError
from ..runtime import get_runtime, tool_wrapper
from ..safety.abend import detect_abend
from ..safety.permissions import check_write_allowed
from ..core.exceptions import PermissionDenied


# ── helpers ────────────────────────────────────────────────────────────────


def _resolve_job_id(token: str) -> str | None:
    """Translate ``"last"`` to the most-recently-submitted job id."""
    if not token:
        return None
    raw = token.strip()
    if raw.lower() == "last":
        rt = get_runtime()
        rec = rt.jobs.last_job()
        return rec.job_id if rec else None
    return raw.upper()


# ── tools ──────────────────────────────────────────────────────────────────


@tool_wrapper("submit_jcl", arg_keys=("pds_member",))
def submit_jcl(pds_member: str) -> str:
    """Submit a pre-existing JCL member to JES (TSO ``SUBMIT 'pds(member)'``).

    The dataset must be in scope (``check_write_allowed``); submission is
    WRITE-tier because the job consumes mainframe CPU / SYSOUT resources.
    The returned job id is stored in session-local history so subsequent
    tools can refer to ``"last"``.

    Args:
        pds_member: ``PDS.NAME(MEMBER)`` of the JCL to submit.
    """
    if not pds_member or not pds_member.strip():
        return "REFUSED: pds_member is required"
    rt = get_runtime()
    target = pds_member.strip().strip("'")
    dataset = target.split("(", 1)[0]
    try:
        check_write_allowed(dataset, rt.cfg)
    except PermissionDenied as e:
        return f"REFUSED: {e}"
    try:
        rec = rt.jobs.submit(target)
    except JclSubmitError as e:
        return f"ERROR: {e}"
    return (
        f"OK: submitted {target}\n"
        f"job_id: {rec.job_id}\n"
        f"status: {rec.last_status}\n"
        f"(use check_job('{rec.job_id}') or check_job('last') to poll)"
    )


@tool_wrapper("check_job", arg_keys=("job_id",))
def check_job(job_id: str) -> str:
    """Return the current JES state of a job.

    States: ``ON INPUT QUEUE`` | ``EXECUTING`` | ``ON HOLD QUEUE`` |
    ``ON OUTPUT QUEUE`` | ``NOT FOUND`` | ``UNKNOWN``.

    Args:
        job_id: JES job id (e.g. ``JOB01234``). The literal ``"last"``
            resolves to the most-recently-submitted id this session.
    """
    resolved = _resolve_job_id(job_id)
    if not resolved:
        return "REFUSED: no last job; provide a job id"
    rt = get_runtime()
    try:
        state = rt.jobs.status(resolved)
    except Exception as e:
        return f"ERROR: {e}"
    return f"job_id={resolved} status={state}"


@tool_wrapper("fetch_sysout", arg_keys=("job_id", "ddname"))
def fetch_sysout(job_id: str, ddname: str = "ALL") -> str:
    """Fetch a job's SYSOUT and surface RC + abend if present.

    Detects abends inside the returned spool body and trips the abend
    lockout the same way a screen-side ``check_for_errors`` would. The
    spool is purged after fetch so the JES output queue stays clean.

    Args:
        job_id: JES job id, or ``"last"`` for the most recent.
        ddname: Reserved for future per-DD filtering (requires SDSF; TSO
            ``OUTPUT`` returns the union). Currently informational only.
    """
    resolved = _resolve_job_id(job_id)
    if not resolved:
        return "REFUSED: no last job; provide a job id"
    rt = get_runtime()
    try:
        result = rt.jobs.fetch_sysout(resolved, ddname=ddname)
    except Exception as e:
        return f"ERROR: {e}"

    # Belt-and-braces abend scan in case the spool format includes an
    # abend code the JES RC parser didn't catch.
    abend_seen = result.abend or detect_abend(result.text)
    if abend_seen:
        rt.abend_state.trip(abend_seen)

    try:
        rt.jobs.purge(resolved)
    except Exception:
        pass

    header = (
        f"job_id={resolved} ddname={ddname.upper() or 'ALL'} "
        f"rc={result.rc} abend={result.abend}"
    )
    if abend_seen and not result.abend:
        header += f" (detected abend: {abend_seen})"
    if abend_seen:
        header += "\nABEND DETECTED — abend lockout tripped"
    return f"{header}\n\n{result.text}"


@tool_wrapper("list_my_jobs")
def list_my_jobs() -> str:
    """List jobs owned by the current userid (TSO ``STATUS`` with no jobid)."""
    rt = get_runtime()
    try:
        jobs = rt.jobs.list_my_jobs()
    except Exception as e:
        return f"ERROR: {e}"
    if not jobs:
        return "(no jobs on queue)"
    lines = [f"{len(jobs)} job(s) on queue:"]
    for jid, state in jobs:
        lines.append(f"  {jid:10} {state}")
    return "\n".join(lines)


@tool_wrapper("cancel_job", arg_keys=("job_id", "confirm_token"))
def cancel_job(job_id: str, confirm_token: str) -> str:
    """Cancel a running or queued job. Two-call CONFIRM-tier.

    First call: pass any token placeholder (e.g. ``"none"``); the tool
    returns a fresh single-use token. Second call: pass that token to
    actually issue ``CANCEL <jobid>``.

    Args:
        job_id: JES job id, or ``"last"``.
        confirm_token: token from the first call. Use ``"none"`` to
            request one.
    """
    resolved = _resolve_job_id(job_id)
    if not resolved:
        return "REFUSED: no last job; provide a job id"
    rt = get_runtime()

    pending = rt.tokens.consume(confirm_token)
    if (
        pending is not None
        and pending.payload.get("op") == "cancel_job"
        and pending.target == resolved
    ):
        try:
            rt.jobs.cancel(resolved)
        except JclSubmitError as e:
            return f"ERROR: {e}"
        return f"OK: cancel issued for {resolved}"

    # No (or wrong) token → issue one.
    issued = rt.tokens.issue(
        target=resolved,
        change_type="cancel_job",
        description=f"cancel {resolved}",
        diff="",
        payload={"op": "cancel_job"},
    )
    return (
        "CONFIRM: cancel requires explicit approval\n"
        f"job_id: {resolved}\n"
        f"tier: confirm\n"
        f"reason: cancel is always confirm-tier (irreversible)\n"
        f"token: {issued.token}\n"
        f"expires in: {rt.cfg.safety.require_confirmation_token_minutes} minute(s)\n\n"
        f"To apply:  cancel_job(job_id=\"{resolved}\", confirm_token=\"{issued.token}\")\n"
        f"To reject: reject_change(token=\"{issued.token}\")"
    )
