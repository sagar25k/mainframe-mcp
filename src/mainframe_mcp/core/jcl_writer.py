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
     terminal, returning a ``JobResult`` with ``text``, ``rc`` and ``abend``
     fields. An S- or U-abend supersedes any ``RC=0`` line elsewhere in the
     spool.
  5. ``purge_output`` runs ``OUTPUT jobid DELETE`` to release the spool.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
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

# Abend codes: S<3 hex> = system abend (S013, S0C7, S322 …);
# U<4 digits> = user/LE abend (U4038, U0100 …).
# Word boundaries on both sides; spool sometimes wraps abend in parens.
_ABEND_PATTERNS = (
    re.compile(r"(?<![A-Z0-9])(S[0-9A-F]{3})(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])(U\d{4})(?![A-Z0-9])"),
)

# Synthetic RC reported when an abend is detected but no numeric RC is found.
# 4095 is larger than any legitimate utility RC; callers must check the abend
# field before trusting rc alone.
ABEND_SYNTHETIC_RC = 4095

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
    """Job submission failed, JCL was rejected, or utility step returned a non-zero RC.

    ``abend_code`` is the system / user abend if any (e.g. ``S0C7``, ``U4038``),
    or None if the failure was a normal non-zero RC. Callers use this to
    decide whether to trip the abend-lockout state.
    """

    def __init__(self, message: str, *, abend_code: str | None = None, rc: int | None = None) -> None:
        super().__init__(message)
        self.abend_code = abend_code
        self.rc = rc


class JclWaitTimeout(Exception):
    """Job did not reach the output queue within the configured timeout."""


class ContentNotEncodable(Exception):
    """All candidate inline-JCL delimiters appear as substrings of the content."""


# ── job result ─────────────────────────────────────────────────────────────


@dataclass(slots=True)
class JobResult:
    text: str
    rc: int | None
    abend: str | None

    @property
    def failed(self) -> bool:
        """True if the job did anything worse than RC=0 with no abend."""
        if self.abend is not None:
            return True
        if self.rc is None:
            return True
        return self.rc != 0


# ── JCL builders ───────────────────────────────────────────────────────────


_JOBNAME_COUNTER = 0
_JOBNAME_LOCK = __import__("threading").Lock()


DLM_CANDIDATES = ("$$", "##", "@@", "++")


def select_dlm(content: str) -> str:
    """Pick the first ``DLM=`` token that doesn't appear in ``content``.

    JCL inline ``DD DATA,DLM=xx`` terminates the data stream at the first
    line equal to ``xx``. If the content itself contains the chosen
    delimiter as a substring, the JCL truncates silently — corrupting the
    written member. We probe ``$$``, ``##``, ``@@``, ``++`` in order and
    raise ``ContentNotEncodable`` if all four collide.
    """
    for delim in DLM_CANDIDATES:
        if delim not in content:
            return delim
    raise ContentNotEncodable(
        "content contains all candidate inline-JCL delimiters "
        f"({list(DLM_CANDIDATES)!r}); rewrite content to omit one or "
        "switch to FTP transport"
    )


# Single-char suffix alphabet (36 values) for userid+1char jobnames.
_JOBNAME_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def make_jobname(userid: str | None = None) -> str:
    """Generate a JES jobname of the form ``<userid><1 char>``.

    Two ADCD host rules constrain the jobname:

      1. JES2 submit exit: jobname must START WITH the submitter's userid
         (``IKJ56328I ... JOBNAME MUST BE YOUR USERID OR MUST START WITH
         YOUR USERID``).
      2. TSO ``STATUS`` / ``OUTPUT`` / ``CANCEL`` only operate on a job
         whose jobname is ``userid + exactly ONE character``. A longer
         suffix (e.g. ``userid + 3 hex``) is accepted by JES2 at submit
         but then rejected by those TSO commands with the SAME IKJ56328I
         message — so job monitoring (check_job / fetch_sysout /
         cancel_job) silently fails. This was masked in earlier phases
         because write verification uses LISTDS (member existence), not
         TSO OUTPUT.

    So the jobname is ``userid + 1 char``, total <= 8. For ADCDC (5
    chars) that's ``ADCDC`` + 1 = 6 chars. The single trailing char
    cycles over 0-9A-Z (36 distinct) for back-to-back uniqueness; the
    collision window is 36 outstanding jobs, ample for verification.

    Long userids: the userid portion is truncated to 7 so ``userid+1``
    never exceeds the 8-char jobname slot. When ``userid`` is None/empty,
    fall back to the legacy ``W<7hex>`` shape (hosts without the exit;
    test fixtures).
    """
    global _JOBNAME_COUNTER
    with _JOBNAME_LOCK:
        _JOBNAME_COUNTER = (_JOBNAME_COUNTER + 1) % len(_JOBNAME_ALPHABET)
        seq = _JOBNAME_COUNTER

    if userid and userid.strip():
        prefix = userid.strip().upper()[:7]  # leave 1 slot for the suffix char
        return f"{prefix}{_JOBNAME_ALPHABET[seq]}"

    ns = time.perf_counter_ns() & 0xFFFFFFF
    return f"W{ns:07X}"


def build_iebgener_jcl(
    jobname: str,
    dataset: str,
    member: str | None,
    content: str,
) -> str:
    """Build IEBGENER JCL that overwrites ``dataset(member)`` with ``content``.

    Uses ``DD DATA,DLM=xx`` with ``xx`` chosen at build time by
    :func:`select_dlm` so the inline SYSUT1 cannot terminate prematurely on
    content that happens to contain the delimiter. Lines beginning with
    ``./ ADD`` etc. are safe — IEBGENER copies bytes literally (this is why
    we prefer it over IEBUPDTE for create/replace).
    """
    target = f"{dataset}({member})" if member else dataset
    delim = select_dlm(content)
    body = content.rstrip("\n").splitlines()
    if not body:
        body = [""]
    lines = [
        f"//{jobname} JOB MSGCLASS=H",
        "//STEP1    EXEC PGM=IEBGENER",
        "//SYSPRINT DD  SYSOUT=*",
        "//SYSIN    DD  DUMMY",
        f"//SYSUT1   DD  DATA,DLM={delim}",
    ]
    lines.extend(body)
    lines.append(delim)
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
    def submit_dsn(self, pds_member: str) -> str:
        """Submit a JCL member that already lives on the host.

        Issues ``SUBMIT 'pds(member)'`` at TSO READY. Faster than the inline
        ``SUBMIT *`` path because no JCL streaming is needed; preferred for
        Phase 4 ``submit_jcl`` tool. Returns the JES job ID parsed from the
        ``JOB <jobname>(JOBnnnnn) SUBMITTED`` message.
        """
        self._ensure_at_ready()
        client = self._session._client
        assert client is not None
        target = pds_member.strip().strip("'")
        client.sendText(f"SUBMIT '{target}'")
        client.sendEnter()
        time.sleep(0.6)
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
            if "NOT IN CATALOG" in upper or "NOT FOUND" in upper:
                raise JclSubmitError(
                    f"SUBMIT '{target}': dataset/member not found.\n{screen[:1500]}"
                )
            if "JCL ERROR" in upper or "IKJ56700A" in upper:
                raise JclSubmitError(
                    f"SUBMIT '{target}': host rejected.\n{screen[:1500]}"
                )
            client.sendEnter()
            time.sleep(0.3)
            try:
                client.waitForField()
            except Exception:
                pass
        raise JclSubmitError(
            f"SUBMIT '{target}': did not return a job id; last screen:\n{screen[:1500]}"
        )

    def cancel(self, jobid_or_name: str) -> str:
        """TSO ``CANCEL`` command. Returns the post-cancel screen tail for diagnostics.

        Accepts a job id (``JOB01234``) or a jobname; the TSO command accepts
        either. Errors raise ``JclSubmitError``.
        """
        self._ensure_at_ready()
        client = self._session._client
        assert client is not None
        target = jobid_or_name.strip()
        client.sendText(f"CANCEL {target}")
        client.sendEnter()
        time.sleep(0.6)
        try:
            client.waitForField()
        except Exception:
            pass
        screen = client.getScreen() or ""
        upper = screen.upper()
        if "JOB NOT FOUND" in upper or "INVALID" in upper and "JOB" in upper:
            raise JclSubmitError(f"CANCEL {target}: job not found or invalid.\n{screen[:1500]}")
        return screen

    def list_my_jobs(self) -> list[tuple[str, str]]:
        """Return ``[(jobid, status), ...]`` from ``STATUS`` (no jobid).

        TSO ``STATUS`` without arguments lists all jobs owned by the current
        userid. Output is one job per line like::

            IKJ56211I JOB W00ABCDE(JOB01234) ON OUTPUT QUEUE

        Each status string is mapped through the same set used by
        :meth:`status`; unknown lines are skipped.
        """
        self._ensure_at_ready()
        client = self._session._client
        assert client is not None
        client.sendText("STATUS")
        client.sendEnter()
        time.sleep(0.5)
        try:
            client.waitForField()
        except Exception:
            pass

        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        rows: list[str] = []
        last_sig: str | None = None
        for _ in range(self._cfg.dataset.max_scrape_pages):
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
                time.sleep(0.3)
                continue
            if any(r.strip() == "READY" for r in page):
                break
            client.sendEnter()
            time.sleep(0.25)

        for line in rows:
            m = _JOBID_RE.search(line)
            if not m:
                continue
            jobid = m.group(2)
            if jobid in seen:
                continue
            status_label = "UNKNOWN"
            for pattern, label in _STATUS_MARKERS:
                if pattern.search(line):
                    status_label = label
                    break
            seen.add(jobid)
            out.append((jobid, status_label))
        return out

    def submit_jcl(self, jcl_text: str) -> str:
        """Return the JES job ID (e.g. ``JOB01234``) after successful submit.

        Uses ``SUBMIT *`` (no ``END()`` clause) — ADCD z/OS 1.10 TSO/E rejects
        multi-character ``END()`` tokens with
        ``IKJ56702I INVALID END CHARACTER(S), <token>``. The default
        ``/*`` terminator card flushes the JCL stream to JES. The plugin
        appends ``/*`` itself so callers don't have to.

        Verified live against ADCD via scripts/phase3_submit_probe.py.
        """
        self._ensure_at_ready()
        client = self._session._client
        assert client is not None

        client.sendText("SUBMIT *")
        client.sendEnter()
        time.sleep(0.6)
        try:
            client.waitForField()
        except Exception:
            pass

        # Confirm we reached the inline-input prompt (IKJ56274A).
        screen = client.getScreen() or ""
        if "IKJ56274A" not in screen.upper() and "JOB STREAM" not in screen.upper():
            # Some setups skip the explicit prompt — proceed regardless,
            # but log the unusual state via the spool-rejection path below
            # if the submit later errors out.
            pass

        for line in jcl_text.splitlines():
            client.sendText(line)
            client.sendEnter()
            time.sleep(0.15)
            try:
                client.waitForField()
            except Exception:
                pass

        # JCL stream terminator. /* is the standard JES end-of-job card.
        client.sendText("/*")
        client.sendEnter()
        time.sleep(1.0)
        try:
            client.waitForField()
        except Exception:
            pass

        # JOB SUBMITTED message can arrive slowly; poll longer than the
        # legacy END(token) path because we don't have a clean ack signal.
        last_screen = ""
        for _ in range(15):
            screen = client.getScreen() or ""
            last_screen = screen
            m = _JOBID_RE.search(screen)
            if m:
                return m.group(2)
            upper = screen.upper()
            if "JCL ERROR" in upper:
                raise JclSubmitError(f"JCL rejected on submit:\n{screen}")
            if (
                "IKJ56702I" in upper
                or "IKJ56718A" in upper
                or "IKJ79200I" in upper  # SUBMIT TERMINATED DUE TO ATTENTION
            ):
                raise JclSubmitError(f"SUBMIT * rejected by TSO:\n{screen}")
            client.sendEnter()
            time.sleep(0.4)
            try:
                client.waitForField()
            except Exception:
                pass
        raise JclSubmitError(
            f"SUBMIT did not return a job id; last screen:\n{last_screen}"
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
    def fetch_output(self, jobid: str) -> JobResult:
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

        rc, abend = self._parse_outcome(rows)
        return JobResult(text="\n".join(rows), rc=rc, abend=abend)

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
        """Return the largest numeric RC found in the spool, or None.

        Note: this method intentionally ignores abends. Callers that need to
        distinguish an abend from a normal RC should use ``_parse_outcome``.
        """
        rows = list(rows)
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

    @staticmethod
    def _parse_abend(rows: Iterable[str]) -> str | None:
        """Return the first system / user abend code in the spool, or None."""
        for line in rows:
            upper = line.upper()
            for pat in _ABEND_PATTERNS:
                m = pat.search(upper)
                if m:
                    return m.group(1)
        return None

    @classmethod
    def _parse_outcome(cls, rows: Iterable[str]) -> tuple[int | None, str | None]:
        """Return ``(rc, abend)``.

        If an abend is present the returned ``rc`` is synthesised to
        :data:`ABEND_SYNTHETIC_RC` so callers that only inspect ``rc`` still
        see a failure code. Callers that care about the specific abend
        should inspect ``abend`` directly.
        """
        rows = list(rows)
        abend = cls._parse_abend(rows)
        rc = cls._parse_rc(rows)
        if abend is not None and (rc is None or rc < ABEND_SYNTHETIC_RC):
            rc = ABEND_SYNTHETIC_RC
        return rc, abend
