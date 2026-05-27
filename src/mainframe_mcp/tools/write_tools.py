"""Write-side dataset tools: edit / create / delete with three-tier autonomy.

All write paths share the same pipeline:

  1. ``permissions.check_write_allowed`` — refuse if scope rules say no.
  2. ``classify_change`` — pick AUTO / CONFIRM / SUGGEST tier.
  3. ``git.snapshot_before_write`` — commit the current mainframe state.
  4. AUTO   → ``_apply_change`` directly (FTP STOR + git commit).
     CONFIRM → issue a confirmation token; ``confirm_change`` later applies.
     SUGGEST → write a proposal file under ``proposals/`` and return its path.

Every tool returns a string; the FastMCP layer surfaces it to the AI.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.exceptions import PermissionDenied, WriteVerificationFailed
from ..core.ftp_client import DatasetNotFound
from ..core.jcl_writer import ContentNotEncodable, JclSubmitError
from ..runtime import get_runtime, tool_wrapper
from ..safety.classifier import Tier, classify_change
from ..safety.permissions import check_write_allowed, is_suggest_only

_PROPOSAL_DIR = Path("./proposals")


# ── public tools ────────────────────────────────────────────────────────────


@tool_wrapper(
    "edit_member",
    arg_keys=("pds_member", "new_content", "description"),
    requires_session=False,
)
def edit_member(pds_member: str, new_content: str, description: str) -> str:
    """Replace the contents of an existing PDS member.

    Pipeline: scope check → snapshot current member to git → classify diff →
    AUTO applies immediately; CONFIRM returns a token; SUGGEST writes a
    proposal file. Refuses outright if the dataset is forbidden by
    ``scope.forbidden_patterns``.

    Args:
        pds_member: ``PDS.NAME(MEMBER)``.
        new_content: Full replacement text for the member.
        description: Short human description of the change (used as git
            commit message and audit log entry).
    """
    return _do_change(
        target=pds_member,
        change_type="logic",
        description=description,
        new_content=new_content,
        baseline_required=True,
    )


@tool_wrapper(
    "create_member",
    arg_keys=("pds_member", "content", "description"),
    requires_session=False,
)
def create_member(pds_member: str, content: str, description: str) -> str:
    """Create a new PDS member with ``content``.

    Always CONFIRM-tier (creating new members is rarely trivial). Refused
    if the dataset is out of scope.

    Args:
        pds_member: ``PDS.NAME(NEWMEM)``.
        content: Member text.
        description: Short human description (commit message).
    """
    return _do_change(
        target=pds_member,
        change_type="create",
        description=description,
        new_content=content,
        baseline_required=False,
    )


@tool_wrapper(
    "delete_member",
    arg_keys=("pds_member", "confirm_token"),
    requires_session=False,
)
def delete_member(pds_member: str, confirm_token: str) -> str:
    """Delete a PDS member.

    Two-step: first call (without a real token) returns a CONFIRM block with
    a token. Second call with the token actually deletes via FTP.

    Args:
        pds_member: ``PDS.NAME(MEMBER)``.
        confirm_token: Token from the first call's CONFIRM response. Use the
            literal string ``"none"`` (or any unknown value) to request a
            fresh token.
    """
    rt = get_runtime()
    try:
        check_write_allowed(_dataset_of(pds_member), rt.cfg)
    except PermissionDenied as e:
        return f"REFUSED: {e}"

    pending = rt.tokens.consume(confirm_token)
    if pending and pending.payload.get("op") == "delete" and pending.target == pds_member:
        return _apply_delete(pds_member, pending.description)

    # Issue a new token.
    issued = rt.tokens.issue(
        target=pds_member,
        change_type="delete",
        description=f"delete {pds_member}",
        diff="",
        payload={"op": "delete"},
    )
    return _format_confirm_response(
        target=pds_member,
        tier=Tier.CONFIRM,
        reason="delete is always confirm-tier",
        diff="",
        token=issued.token,
        expires_in_minutes=rt.cfg.safety.require_confirmation_token_minutes,
    )


@tool_wrapper("confirm_change", arg_keys=("token",), requires_session=False)
def confirm_change(token: str) -> str:
    """Apply a previously-issued CONFIRM-tier change.

    Args:
        token: Single-use token returned by an earlier write tool's CONFIRM
            response. Expires after the configured TTL.
    """
    rt = get_runtime()
    pending = rt.tokens.consume(token)
    if pending is None:
        return "REFUSED: token unknown or expired"

    payload = pending.payload
    op = payload.get("op")
    if op == "delete":
        return _apply_delete(pending.target, pending.description)

    if op not in {"edit", "create"}:
        return f"ERROR: unsupported op {op!r}"

    target = pending.target
    new_content = payload["new_content"]
    pre_commit_sha = rt.git.head_sha()

    unverifiable_detail: str | None = None
    try:
        rt.datasets.put_member(target, new_content)
    except DatasetNotFound:
        return f"ERROR: dataset not found on host: {target}"
    except NotImplementedError as e:
        return f"ERROR: {e}"
    except ContentNotEncodable as e:
        return f"ERROR: content not encodable for JCL transport: {e}"
    except JclSubmitError as e:
        if e.abend_code:
            rt.abend_state.trip(e.abend_code)
            return f"ERROR: {e}"
        if e.rc is None:
            unverifiable_detail = str(e)
        else:
            return f"ERROR: {e}"

    ds, mem = _split_pds_member(target)
    rt.git.write_file(ds, mem, new_content)
    sha = rt.git.commit_change(ds, mem, pending.description)

    try:
        verified = rt.datasets.member_exists(target)
    except Exception as e:
        verified = False
        verify_detail = f"verification probe raised: {e}"
    else:
        verify_detail = "member not visible in PDS after submit"

    if not verified:
        try:
            rt.git.reset_hard_to(pre_commit_sha)
        except Exception as e:  # pragma: no cover
            return (
                f"ERROR: WriteVerificationFailed for {target}: {verify_detail}; "
                f"AND git rollback failed: {e}."
            )
        suffix = ""
        if unverifiable_detail:
            suffix = f"\nJES detail: {unverifiable_detail[:400]}"
        return (
            f"ERROR: WriteVerificationFailed for {target}: {verify_detail}. "
            f"Local git commit rolled back to {pre_commit_sha[:12]}.{suffix}"
        )

    note = ""
    if unverifiable_detail:
        note = "\nnote: JES spool was unreadable; success confirmed by read-back probe."
    return (
        f"OK: applied change to {target}\n"
        f"git commit: {sha[:12]}\n"
        f"description: {pending.description}{note}"
    )


@tool_wrapper("reject_change", arg_keys=("token",), requires_session=False)
def reject_change(token: str) -> str:
    """Discard a pending CONFIRM-tier change without applying it.

    Args:
        token: Token previously issued by a write tool.
    """
    rt = get_runtime()
    ok = rt.tokens.reject(token)
    if not ok:
        return "REFUSED: token unknown or already expired"
    return f"OK: rejected pending change (token {token[:8]}...)"


@tool_wrapper("list_pending_changes", requires_session=False)
def list_pending_changes() -> str:
    """List CONFIRM-tier changes that have a live token."""
    rt = get_runtime()
    items = rt.tokens.list_pending()
    if not items:
        return "(no pending changes)"
    lines = [f"{len(items)} pending change(s):"]
    for item in items:
        lines.append(
            f"  token={item.token[:8]}... target={item.target} "
            f"op={item.payload.get('op')} desc={item.description!r}"
        )
    return "\n".join(lines)


@tool_wrapper(
    "propose_change",
    arg_keys=("target", "description", "proposed_diff"),
    requires_session=False,
)
def propose_change(target: str, description: str, proposed_diff: str) -> str:
    """Write a suggest-only proposal to ``proposals/`` and return its path.

    Used for SUGGEST-tier datasets (security exits, audit code, …) where
    the AI must never touch the host. The user reviews the proposal and
    applies it manually if desired.

    Args:
        target: Dataset / dataset(member) the proposal applies to.
        description: One-line description.
        proposed_diff: Unified-diff text describing the proposed change.
    """
    _PROPOSAL_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    safe = target.replace("'", "").replace("/", "_").replace("(", "_").replace(")", "")
    out = _PROPOSAL_DIR / f"{ts}_{safe}.diff"
    body = (
        f"# Proposal target: {target}\n"
        f"# Description:    {description}\n"
        f"# Generated:      {datetime.now(timezone.utc).isoformat()}\n"
        f"# Reason: target matches scope.suggest_only_patterns or was "
        f"explicitly proposed.\n\n"
        f"{proposed_diff}\n"
    )
    out.write_text(body, encoding="utf-8")
    return f"OK: proposal written to {out}\n(no mainframe changes were made)"


# ── internals ──────────────────────────────────────────────────────────────


def _do_change(
    *,
    target: str,
    change_type: str,
    description: str,
    new_content: str,
    baseline_required: bool,
) -> str:
    rt = get_runtime()
    cfg = rt.cfg

    try:
        check_write_allowed(_dataset_of(target), cfg)
    except PermissionDenied as e:
        return f"REFUSED: {e}"

    ds, mem = _split_pds_member(target)

    # Fetch baseline (current mainframe content) for diff + snapshot.
    baseline: str | None = None
    if baseline_required:
        try:
            baseline = rt.datasets.read_member(target)
        except DatasetNotFound:
            return f"ERROR: member not found: {target}"
        except NotImplementedError as e:
            return f"ERROR: {e}"
        # Snapshot the original to git BEFORE doing anything else.
        try:
            rt.git.snapshot_before_write(ds, mem, baseline)
        except Exception as e:
            return f"ERROR: workspace snapshot failed: {e}"

    diff = rt.git.diff_against_proposed(ds, mem, new_content)

    if is_suggest_only(target, cfg):
        return _write_suggest_proposal(target, description, diff)

    tier = classify_change(target, change_type, diff, cfg=cfg)

    if tier is Tier.AUTO:
        return _apply_change(
            target=target,
            description=description,
            new_content=new_content,
            tier_label="auto-apply",
        )

    if tier is Tier.SUGGEST:
        return _write_suggest_proposal(target, description, diff)

    # CONFIRM tier.
    pending = rt.tokens.issue(
        target=target,
        change_type=change_type,
        description=description,
        diff=diff,
        payload={
            "op": "create" if change_type == "create" else "edit",
            "new_content": new_content,
        },
    )
    return _format_confirm_response(
        target=target,
        tier=tier,
        reason=f"{change_type} change classified as confirm-tier",
        diff=diff,
        token=pending.token,
        expires_in_minutes=cfg.safety.require_confirmation_token_minutes,
    )


def _apply_change(*, target: str, description: str, new_content: str, tier_label: str) -> str:
    rt = get_runtime()

    # Capture pre-commit HEAD so we can roll back if the post-submit
    # verification fails. This sha is the safety anchor for the
    # WriteVerificationFailed rollback below.
    pre_commit_sha = rt.git.head_sha()

    unverifiable_detail: str | None = None
    try:
        rt.datasets.put_member(target, new_content)
    except DatasetNotFound:
        return f"ERROR: dataset not found on host: {target}"
    except NotImplementedError as e:
        return f"ERROR: {e}"
    except ContentNotEncodable as e:
        return f"ERROR: content not encodable for JCL transport: {e}"
    except JclSubmitError as e:
        if e.abend_code:
            # Abend on the write path trips the lockout exactly like a read-time
            # detection — protects the next N tool calls from acting on a host
            # in a bad state.
            rt.abend_state.trip(e.abend_code)
            return f"ERROR: {e}"
        if e.rc is None:
            # JES spool was unreadable (purged before fetch, or no RC parsed).
            # Don't conclude failure from JES alone — fall through to the
            # read-back verify. member_exists is ground truth.
            unverifiable_detail = str(e)
        else:
            return f"ERROR: {e}"

    ds, mem = _split_pds_member(target)
    rt.git.write_file(ds, mem, new_content)
    sha = rt.git.commit_change(ds, mem, description)

    # Post-submit verification — confirm the member actually exists on
    # the host. Without this, a JES-side failure (purged spool, RACF
    # denial, JCL error) would let the tool falsely report success.
    try:
        verified = rt.datasets.member_exists(target)
    except Exception as e:
        verified = False
        verify_detail = f"verification probe raised: {e}"
    else:
        verify_detail = "member not visible in PDS after submit"

    if not verified:
        # Roll back the just-made commit. snapshot_before_write commit
        # (if any) stays so the audit trail still has the baseline.
        try:
            rt.git.reset_hard_to(pre_commit_sha)
        except Exception as e:  # pragma: no cover
            return (
                f"ERROR: WriteVerificationFailed for {target}: {verify_detail}; "
                f"AND git rollback failed: {e}. Workspace may be out of sync — "
                f"inspect manually."
            )
        suffix = ""
        if unverifiable_detail:
            suffix = f"\nJES detail: {unverifiable_detail[:400]}"
        return (
            f"ERROR: WriteVerificationFailed for {target}: {verify_detail}. "
            f"Local git commit rolled back to {pre_commit_sha[:12]}. "
            f"Investigate JES2 spool / RACF authority / JCL syntax before retrying."
            f"{suffix}"
        )

    note = ""
    if unverifiable_detail:
        note = "\nnote: JES spool was unreadable; success confirmed by read-back probe."
    return (
        f"OK: {tier_label} applied to {target}\n"
        f"git commit: {sha[:12]}\n"
        f"description: {description}{note}"
    )


def _apply_delete(target: str, description: str) -> str:
    """Shared apply path for member deletes (direct-token and confirm_change)."""
    rt = get_runtime()
    pre_commit_sha = rt.git.head_sha()

    unverifiable_detail: str | None = None
    try:
        rt.datasets.delete_member(target)
    except DatasetNotFound:
        return f"ERROR: member not found: {target}"
    except NotImplementedError as e:
        return f"ERROR: {e}"
    except JclSubmitError as e:
        if e.abend_code:
            rt.abend_state.trip(e.abend_code)
            return f"ERROR: {e}"
        if e.rc is None:
            unverifiable_detail = str(e)
        else:
            return f"ERROR: {e}"

    # Maintain the workspace mirror so git reflects host state.
    from ..core.git_helper import safe_member_path

    ds, mem = _split_pds_member(target)
    path = safe_member_path(rt.git.workspace, ds, mem)
    try:
        if path.is_file():
            path.unlink()
            rt.git.commit_change(ds, mem, f"delete {target}: {description}")
    except Exception:  # pragma: no cover
        pass

    # Post-submit verification — member must be ABSENT from the PDS.
    try:
        still_present = rt.datasets.member_exists(target)
    except Exception as e:
        still_present = True
        verify_detail = f"verification probe raised: {e}"
    else:
        verify_detail = "member still listed in PDS after delete submit"

    if still_present:
        try:
            rt.git.reset_hard_to(pre_commit_sha)
        except Exception as e:  # pragma: no cover
            return (
                f"ERROR: WriteVerificationFailed for delete {target}: {verify_detail}; "
                f"AND git rollback failed: {e}. Workspace may be out of sync."
            )
        suffix = ""
        if unverifiable_detail:
            suffix = f"\nJES detail: {unverifiable_detail[:400]}"
        return (
            f"ERROR: WriteVerificationFailed for delete {target}: {verify_detail}. "
            f"Local git commit rolled back to {pre_commit_sha[:12]}. "
            f"Investigate JES2 spool / RACF authority before retrying.{suffix}"
        )

    note = ""
    if unverifiable_detail:
        note = "\nnote: JES spool was unreadable; absence confirmed by read-back probe."
    return f"OK: deleted {target}{note}"


def _write_suggest_proposal(target: str, description: str, diff: str) -> str:
    _PROPOSAL_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    safe = target.replace("'", "").replace("/", "_").replace("(", "_").replace(")", "")
    out = _PROPOSAL_DIR / f"{ts}_{safe}.diff"
    out.write_text(
        f"# Proposal target: {target}\n"
        f"# Description:    {description}\n"
        f"# Tier:            SUGGEST (matched scope.suggest_only_patterns)\n\n"
        f"{diff}\n",
        encoding="utf-8",
    )
    return (
        f"SUGGESTED: change not applied (target is suggest-only).\n"
        f"Proposal written to {out}\n"
        f"description: {description}"
    )


def _format_confirm_response(
    *,
    target: str,
    tier: Tier,
    reason: str,
    diff: str,
    token: str,
    expires_in_minutes: int,
) -> str:
    diff_block = diff or "(no diff — creation or deletion)"
    return (
        "CONFIRM: change requires explicit approval\n"
        f"target: {target}\n"
        f"tier: {tier.value}\n"
        f"reason: {reason}\n"
        f"token: {token}\n"
        f"expires in: {expires_in_minutes} minute(s)\n\n"
        f"DIFF:\n{diff_block}\n\n"
        f"To apply:  confirm_change(token=\"{token}\")\n"
        f"To reject: reject_change(token=\"{token}\")"
    )


def _dataset_of(pds_member: str) -> str:
    """Strip ``(MEMBER)`` from a PDS member specification."""
    s = pds_member.strip().strip("'")
    if "(" in s and s.endswith(")"):
        return s.split("(", 1)[0]
    return s


def _split_pds_member(pds_member: str) -> tuple[str, str | None]:
    s = pds_member.strip().strip("'")
    if "(" in s and s.endswith(")"):
        ds, mem = s.split("(", 1)
        return ds.upper(), mem[:-1].upper()
    return s.upper(), None
