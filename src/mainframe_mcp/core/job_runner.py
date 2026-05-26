"""High-level job orchestration on top of JclWriter.

Phase 4 surfaces five tools (submit_jcl, check_job, fetch_sysout,
list_my_jobs, cancel_job). Most of the wire-level machinery already
exists in ``jcl_writer`` for Phase 3's inline write transport; this
module composes it into a tool-friendly API and adds:

  * a process-wide "recent jobs" list so the AI can refer to "the last
    job" naturally;
  * status normalisation (raw "ON OUTPUT QUEUE" mapped to user-friendly
    "OUTPUT", with EXECUTING and queue-side variants exposed verbatim);
  * abend detection on fetched SYSOUT — trips ``abend_state`` lockout
    the same way an explicit ``check_for_errors`` call would, so a JES-
    side abend stops automation just like a screen-side one.
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass

from ..config import Config
from .ispf_dataset import IspfDatasetAdapter
from .jcl_writer import (
    ABEND_SYNTHETIC_RC,
    JclSubmitError,
    JclWriter,
    JobResult,
)
from .session import MainframeSession

logger = logging.getLogger("mainframe_mcp.job_runner")


# Mainframe job IDs are <APP><digits>, with the prefix being JOB / TSU /
# STC and the digit count 4-7 depending on JES installation defaults. We
# treat anything matching this loose shape as a candidate.
_JOB_PREFIXES = ("JOB", "STC", "TSU", "JES2")


@dataclass(slots=True)
class JobRecord:
    job_id: str
    submitted_from: str          # the source dataset(member) or "inline"
    last_status: str = "SUBMITTED"
    last_rc: int | None = None
    last_abend: str | None = None


class JobRunner:
    """Wraps JclWriter with job-history tracking + tool-friendly responses."""

    HISTORY_CAP = 32

    def __init__(self, session: MainframeSession, cfg: Config, ispf: IspfDatasetAdapter) -> None:
        self._session = session
        self._cfg = cfg
        self._ispf = ispf
        self._lock = threading.RLock()
        self._history: deque[JobRecord] = deque(maxlen=self.HISTORY_CAP)

    # ── helpers ────────────────────────────────────────────────────────
    def _writer(self) -> JclWriter:
        return JclWriter(self._session, self._cfg, self._ispf._ensure_at_tso_ready)

    def _record(self, rec: JobRecord) -> None:
        with self._lock:
            # Replace the existing record if we already track this job.
            for i, existing in enumerate(self._history):
                if existing.job_id == rec.job_id:
                    self._history[i] = rec
                    return
            self._history.append(rec)

    def last_job(self) -> JobRecord | None:
        with self._lock:
            return self._history[-1] if self._history else None

    def history(self) -> list[JobRecord]:
        with self._lock:
            return list(self._history)

    @staticmethod
    def looks_like_job_id(token: str) -> bool:
        t = token.strip().upper()
        for p in _JOB_PREFIXES:
            if t.startswith(p) and t[len(p):].isdigit() and 4 <= len(t) - len(p) <= 7:
                return True
        return False

    # ── operations ─────────────────────────────────────────────────────
    def submit(self, pds_member: str) -> JobRecord:
        with self._lock:
            self._session.ensure_connected()
            job_id = self._writer().submit_dsn(pds_member)
        rec = JobRecord(job_id=job_id, submitted_from=pds_member, last_status="SUBMITTED")
        self._record(rec)
        return rec

    def status(self, job_id: str) -> str:
        with self._lock:
            self._session.ensure_connected()
            s = self._writer().status(job_id)
        # Persist into history if we know this job.
        with self._lock:
            for rec in self._history:
                if rec.job_id == job_id:
                    rec.last_status = s
                    break
        return s

    def fetch_sysout(self, job_id: str, ddname: str = "ALL") -> JobResult:
        """Fetch the spool. ``ddname`` is currently informational only — TSO
        ``OUTPUT`` dumps all SYSOUT DDs; per-DD filtering would need SDSF.
        """
        with self._lock:
            self._session.ensure_connected()
            result = self._writer().fetch_output(job_id)
        with self._lock:
            for rec in self._history:
                if rec.job_id == job_id:
                    rec.last_rc = result.rc
                    rec.last_abend = result.abend
                    if result.abend or (result.rc is not None and result.rc != 0):
                        rec.last_status = "OUTPUT (FAILED)"
                    else:
                        rec.last_status = "OUTPUT"
                    break
        return result

    def purge(self, job_id: str) -> None:
        with self._lock:
            self._session.ensure_connected()
            self._writer().purge_output(job_id)

    def cancel(self, jobid_or_name: str) -> str:
        """Issue TSO CANCEL. Returns the screen tail for caller-side rendering."""
        with self._lock:
            self._session.ensure_connected()
            screen = self._writer().cancel(jobid_or_name)
        # Mark in history if we know the job.
        target = jobid_or_name.strip().upper()
        with self._lock:
            for rec in self._history:
                if rec.job_id.upper() == target:
                    rec.last_status = "CANCELLED"
                    break
        return screen

    def list_my_jobs(self) -> list[tuple[str, str]]:
        with self._lock:
            self._session.ensure_connected()
            jobs = self._writer().list_my_jobs()
        # Refresh history with anything we already track.
        known = {rec.job_id: rec for rec in self.history()}
        for job_id, status_label in jobs:
            rec = known.get(job_id)
            if rec is not None:
                rec.last_status = status_label
        return jobs
