"""TSO ``SUBMIT *`` + IEBGENER / IEBUPDTE write transport.

When FTP is unreachable, dataset writes go through this path:

  1. Build JCL (``build_iebgener_jcl`` for create/replace,
     ``build_iebupdte_delete_jcl`` for delete).
  2. ``JclWriter.submit_jcl`` issues ``SUBMIT * END(ENDJCL)`` at TSO READY,
     streams the JCL lines, and parses the resulting
     ``JOB jobname(JOBnnnnn) SUBMITTED`` message for the job ID.
  3. ``wait_for_completion`` polls ``STATUS jobid`` every 2 s until status
     becomes ``ON OUTPUT QUEUE`` (or ``NOT FOUND`` — already purged).
  4. ``fetch_output`` runs ``OUTPUT jobid`` and scrapes the spool back to
     terminal, returning ``(text, rc)`` where rc is parsed from utility
     return-code messages.
  5. ``purge_output`` runs ``OUTPUT jobid DELETE`` to release the spool.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Callable, Iterable

from ..config import Config
from .screen_parser import normalize_screen
from .session import MainframeSession

logger = logging.getLogger("mainframe_mcp.jcl_writer")


# ── parsing patterns ───────────────────────────────────────────────────────

# IKJ56250I JOB jobname(JOBnnnnn) SUBMITTED   (most common)
# Also: "$HASP100 jobname ON INTRDR" / "$HASP165 jobname ENDED ..."
_JOBID_RE = re.compile(
    r"JOB\s+(\S+)\(([A-Z]{2,5}\d{4,7})\)\s+SUBMITTED",
    re.IGNORECASE,
)

# Return-code variants emitted by utility programs and JES.
_RC_PATTERNS = (
    re.compile(r"COND\s+CODE\s+(\d{4})"),                # IEFnnn
    re.compile(r"RETURN\s+CODE\s+(\d{4})"),
    re.compile(r"MAXIMUM\s+CONDITION\s+CODE\s+(\d{4})"),
    re.compile(r"\bRC\s*=\s*(\d{1,4})\b"),
    re.compile(r"\bCC\s+(\d{4})\b"),
    re.compile(r"MAXCC\s+(\d{1,4})"),
)

_STATUS_MARKERS = (
    (re.compile(r"ON\s+OUTPUT\s+QUEUE", re.IGNORECASE), "ON OUTPUT QUEUE"),
    (re.compile(r"EXECUTING", re.IGNORECASE), "EXECUTING"),
    (re.compile(r"ON\s+INPUT\s+QUEUE", re.IGNORECASE), "ON INPUT QUEUE"),
    (re.compile(r"ON\s+HOLD\s+QUEUE", re.IGNORECASE), "ON HOLD QUEUE"),
    (re.compile(r"IS\s+NOT\s+(?:ON\s+)?(?:THE\s+)?(?:OUTPUT\s+)?QUEUE", re.IGNORECASE), "NOT FOUND"),
    (re.compile(r"JOB\s+\S+\s+IS\s+UNKNOWN", re.IGNORECASE), "NOT FOUND"),
    (re.compile(r"NOT\s+FOUND", re.IGNORECASE), "NOT FOUND"),
)


# ── exceptions ─────────────────────────────────────────────────────────────


class JclSubmitError(Exception):
    """Job submission failed, JCL was rejected, or utility step returned a non-zero RC."""


class JclWaitTimeout(Exception):
    """Job did not reach the output queue within the configured timeout."""


# ── JCL builders ───────────────────────────────────────────────────────────


_JOBNAME_COUNTER = 0
_JOBNAME_LOCK = __import__("threading").Lock()


def make_jobname() -> str:
    """``W`` + 7 hex chars (low bits of a nanosecond counter) = 8 chars total.

    Distinct enough that rapid back-to-back writes don't share a name. The
    process-wide counter ensures uniqueness even within a single nanosecond.
    """
    global _JOBNAME_COUNTER
    with _JOBNAME_LOCK:
        _JOBNAME_COUNTER = (_JOBNAME_COUNTER + 1) & 0xFFF
        seq = _JOBNAME_COUNTER
    ns = time.perf_counter_ns() & 0xFFFF
    bits = ((ns << 12) | seq) & 0xFFFFFFF
    return f"W{bits:07X}"


def build_iebgener_jcl(
    jobname: str,
    dataset: str,
    member: str | None,
    content: str,
) -> str:
    """Build IEBGENER JCL that overwrites ``dataset(member)`` with ``content``.

    Uses ``DD DATA,DLM=$$`` so the inline SYSUT1 can contain ``/*`` without
    being truncated. Lines beginning with ``./ ADD`` etc. are safe here —
    IEBGENER copies bytes literally (this is why we prefer it over IEBUPDTE
    for create/replace).
    """
    target = f"{dataset}({member})" if member else dataset
    body = content.rstrip("\n").splitlines()
    if not body:
        body = [""]
    lines = [
        f"//{jobname} JOB MSGCLASS=H",
        "//STEP1    EXEC PGM=IEBGENER",
        "//SYSPRINT DD  SYSOUT=*",
        "//SYSIN    DD  DUMMY",
        "//SYSUT1   DD  DATA,DLM=$$",
    ]
    lines.extend(body)
    lines.append("$$")
    lines.append(f"//SYSUT2   DD  DSN={target},DISP=SHR")
    lines.append("//")
    return "\n".join(lines) + "\n"


def build_iebupdte_delete_jcl(jobname: str, dataset: str, member: str) -> str:
    """IEBUPDTE control card to delete a single PDS member."""
    return "\n".join(
        [
            f"//{jobname} JOB MSGCLASS=H",
            "//STEP1    EXEC PGM=IEBUPDTE,PARM=MOD",
            "//SYSPRINT DD  SYSOUT=*",
            f"//SYSUT1   DD  DSN={dataset},DISP=SHR",
            f"//SYSUT2   DD  DSN={dataset},DISP=SHR",
            "//SYSIN    DD  *",
            f"./ DELETE NAME={member}",
            "/*",
            "//",
        ]
    ) + "\n"


# ── JCL submitter ─────────────────────────────────────────────────────────


class JclWriter:
    """Drive ``SUBMIT *`` + ``STATUS`` + ``OUTPUT`` from TSO READY."""

    SUBMIT_END_TOKEN = "ENDJCL"

    def __init__(
        self,
        session: MainframeSession,
        cfg: Config,
        ensure_at_ready: Callable[[], None],
    ) -> None:
        self._session = session
        self._cfg = cfg
        self._ensure_at_ready = ensure_at_ready

    # ── submit ─────────────────────────────────────────────────────────
    def submit_jcl(self, jcl_text: str) -> str:
        """Return the JES job ID (e.g. ``JOB01234``) after successful submit."""
        self._ensure_at_ready()
        client = self._session._client
        assert client is not None

        client.sendText(f"SUBMIT * END({self.SUBMIT_END_TOKEN})")
        client.sendEnter()
        time.sleep(0.5)
        try:
            client.waitForField()
        except Exception:
            pass

        for line in jcl_text.splitlines():
            # SUBMIT * accepts each line of input via the normal field-fill +
            # ENTER cycle. Pace the keystrokes so the host keeps up.
            client.sendText(line)
            client.sendEnter()
            time.sleep(0.12)
            try:
                client.waitForField()
            except Exception:
                pass

        # Terminator line ends the inline input mode and triggers submit.
        client.sendText(self.SUBMIT_END_TOKEN)
        client.sendEnter()
        time.sleep(0.7)
        try:
            client.waitForField()
        except Exception:
            pass

        for _ in range(8):
            screen = client.getScreen() or ""
            m = _JOBID_RE.search(screen)
            if m:
                return m.group(2)
            upper = screen.upper()
            if "JCL ERROR" in upper or "INVALID" in upper and "JCL" in upper:
                raise JclSubmitError(f"JCL rejected on submit:\n{screen}")
            client.sendEnter()
            time.sleep(0.3)
            try:
                client.waitForField()
            except Exception:
                pass
        raise JclSubmitError(
            f"SUBMIT did not return a job id; last screen:\n{screen}"
        )

    # ── status ─────────────────────────────────────────────────────────
    def status(self, jobid: str) -> str:
        """One of ON OUTPUT QUEUE / EXECUTING / ON INPUT QUEUE /
        ON HOLD QUEUE / NOT FOUND / UNKNOWN.
        """
        self._ensure_at_ready()
        client = self._session._client
        assert client is not None
        client.sendText(f"STATUS {jobid}")
        client.sendEnter()
        time.sleep(0.4)
        try:
            client.waitForField()
        except Exception:
            pass
        screen = client.getScreen() or ""
        for pattern, label in _STATUS_MARKERS:
            if pattern.search(screen):
                return label
        return "UNKNOWN"

    def wait_for_completion(
        self,
        jobid: str,
        *,
        timeout: float = 60.0,
        poll_interval: float = 2.0,
    ) -> str:
        deadline = time.monotonic() + timeout
        last = "UNKNOWN"
        while time.monotonic() < deadline:
            current = self.status(jobid)
            last = current
            if current in {"ON OUTPUT QUEUE", "NOT FOUND"}:
                return current
            time.sleep(poll_interval)
        raise JclWaitTimeout(
            f"job {jobid} did not complete in {timeout:.0f}s (last status: {last})"
        )

    # ── output ─────────────────────────────────────────────────────────
    def fetch_output(self, jobid: str) -> tuple[str, int | None]:
        """Run ``OUTPUT jobid`` and scrape its terminal-bound spool dump."""
        self._ensure_at_ready()
        client = self._session._client
        assert client is not None
        client.sendText(f"OUTPUT {jobid}")
        client.sendEnter()
        time.sleep(0.5)

        rows: list[str] = []
        last_sig: str | None = None
        for _ in range(self._cfg.dataset.max_scrape_pages):
            try:
                client.waitForField()
            except Exception:
                pass
            screen = client.getScreen() or ""
            page = normalize_screen(screen)
            sig = "|".join(r.rstrip() for r in page)
            if sig == last_sig:
                break
            rows.extend(page)
            last_sig = sig
            joined = " ".join(line.rstrip() for line in page).rstrip()
            if joined.endswith("***"):
                client.sendEnter()
                continue
            if any(r.strip() == "READY" for r in page):
                break
            client.sendEnter()
            time.sleep(0.25)

        return "\n".join(rows), self._parse_rc(rows)

    def purge_output(self, jobid: str) -> None:
        try:
            self._ensure_at_ready()
        except Exception:
            return
        client = self._session._client
        if client is None:
            return
        try:
            client.sendText(f"OUTPUT {jobid} DELETE")
            client.sendEnter()
            time.sleep(0.4)
            # Page past any continuation prompts to reach READY again.
            for _ in range(4):
                screen = client.getScreen() or ""
                if any(r.strip() == "READY" for r in normalize_screen(screen)):
                    break
                client.sendEnter()
                time.sleep(0.3)
        except Exception as e:  # pragma: no cover
            logger.debug("purge_output(%s) raised %s", jobid, e)

    # ── helpers ────────────────────────────────────────────────────────
    @staticmethod
    def _parse_rc(rows: Iterable[str]) -> int | None:
        """Return the largest RC found in the spool, or None if absent."""
        codes: list[int] = []
        for line in rows:
            upper = line.upper()
            for pat in _RC_PATTERNS:
                for m in pat.finditer(upper):
                    try:
                        codes.append(int(m.group(1)))
                    except (ValueError, IndexError):
                        pass
        return max(codes) if codes else None
