"""Dataset I/O via TN3270 — TSO command + ISPF Browse hybrid.

Used when the z/OS FTP server is unreachable. Three of the four operations
(list_datasets, list_members, get_dataset_info) issue TSO commands at the
TSO READY prompt and scrape the text output, which is far more deterministic
than navigating ISPF Entry Panels with cursor positioning. The fourth
(read_member) uses TSO ``PRINTDS`` to dump member contents to the terminal,
falling back to ISPF Browse paging if needed.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Iterable

from ..config import Config
from .ftp_client import DatasetInfo, DatasetNotFound
from .jcl_writer import (
    JclSubmitError,
    JclWaitTimeout,
    JclWriter,
    build_iebgener_jcl,
    build_iebupdte_delete_jcl,
    make_jobname,
)
from .screen_parser import normalize_screen
from .session import MainframeSession

logger = logging.getLogger("mainframe_mcp.ispf_dataset")

_DATASET_NAME_RE = re.compile(
    r"\b([A-Z@#$][A-Z0-9@#$\-]{0,7}(?:\.[A-Z@#$][A-Z0-9@#$\-]{0,7}){1,21})\b"
)
_MEMBER_NAME_RE = re.compile(r"^[A-Z@#$][A-Z0-9@#$]{0,7}$")
_PDS_MEMBER_RE = re.compile(r"^([A-Z0-9@#$.]+)\(([A-Z0-9@#$]+)\)$", re.IGNORECASE)

# ── ISPF flavor strings ────────────────────────────────────────────────────
#
# The Phase 2 read path drives ISPF 3.4. Two ISPF/PDF distributions ship with
# different panel chrome:
#
#   * IBM ISPF/PDF (the version on ADCD z/OS 1.10 and later) titles the entry
#     panel "Data Set List Utility" and labels the prefix field
#     "Dsname Level . . ." with a dot-leader marker.
#   * TK5's MVS 3.8j ships Rocket Software's RFE (a 3rd-party Edit/Browse
#     replacement for IBM PDF) which titles the same panel "RFE DSLIST" and
#     labels the prefix field "Data set name prefix ==>" with an arrow marker.
#
# Phase 2 originally hardcoded the IBM labels. The lists below let the same
# code path drive either flavor without a config flag — detected by signature.
#
_DSLIST_TITLE_MARKERS: tuple[str, ...] = (
    "Data Set List Utility",   # IBM ISPF/PDF (ADCD / z/OS)
    "RFE DSLIST",              # Rocket RFE  (TK4-/TK5 MVS 3.8j)
)
_DSLIST_FIELD_LABELS: tuple[str, ...] = (
    "Dsname Level",            # IBM PDF (dot leader follows)
    "Data set name prefix",    # RFE      (arrow marker follows)
)

_NOT_FOUND_MARKERS = (
    "DATA SET NOT FOUND",
    "MEMBER NOT FOUND",
    "NOT IN CATALOG",
    "NOTHING FOUND",
    "NO DATA SET NAMES FOUND",
    "ENTRY NOT FOUND",
    "IDC3012I",          # IDCAMS: dataset not found
    "IKJ56228I",         # TSO: data set not found
    "IKJ56649I",         # TSO: member not found
)
_MORE_PROMPT = "***"
_TSO_READY_LINE = "READY"


class IspfDatasetAdapter:
    """TSO-command-driven implementation of the dataset I/O surface."""

    def __init__(self, session: MainframeSession, cfg: Config) -> None:
        self._session = session
        self._cfg = cfg
        self._lock = threading.RLock()

    # ── public API ──────────────────────────────────────────────────────
    def list_datasets(self, pattern: str) -> list[str]:
        prefix = pattern.split("*", 1)[0].strip().rstrip(".").upper()
        if not prefix:
            return []
        with self._lock:
            self._session.ensure_connected()
            output = self._run_tso_command(f"LISTC LEVEL({prefix})")
        return self._extract_dataset_names_listc(output, prefix=prefix)

    def list_members(self, pds: str) -> list[str]:
        pds = pds.strip().upper().strip("'")
        with self._lock:
            self._session.ensure_connected()
            output = self._run_tso_command(f"LISTDS '{pds}' MEMBERS")
        if self._mentions_not_found(output):
            raise DatasetNotFound(pds)
        return self._extract_member_names(output)

    def read_member(self, pds_member: str) -> str:
        """Read a PDS member via the ISPF 3.4 (DSLIST) ``M`` → ``B`` flow.

        Canonical browse path that sidesteps Entry-Panel cursor positioning:

        1. ``=3.4`` → DSLIST entry panel.
        2. Fill ``Dsname Level`` with the PDS name, ENTER → DSLIST result list.
        3. Locate the row containing the PDS; ``MoveCursor(row, 2)``, send ``M``,
           ENTER → member list panel for that PDS.
        4. Locate the row containing the target member; ``MoveCursor(row, 2)``,
           send ``B``, ENTER → BROWSE mode on that member.
        5. Capture data lines, page with PF8 until ``BOTTOM OF DATA``.
        6. PF3 × 3 to back out (Browse → MemberList → DSLIST → 3.4 entry / Primary).
        """
        ds, member = self._split_pds_member(pds_member)
        client = self._session._client

        with self._lock:
            self._session.ensure_connected()
            assert client is not None
            self._ensure_at_ispf_primary()

            # Step 1-2: 3.4 entry panel. Accept either IBM PDF or RFE titling.
            self._session.send_text("=3.4")
            self._session.send_aid("ENTER")
            self._wait_for_dslist_entry_panel(timeout=8)
            self._fill_3_4_dsname_level(ds)
            self._session.send_aid("ENTER")
            time.sleep(0.6)
            try:
                client.waitForField()
            except Exception:
                pass

            # Step 3: locate PDS row on DSLIST result.
            rows = normalize_screen(self._session.get_raw_screen())
            if self._mentions_not_found(rows):
                self._return_to_ispf_primary()
                raise DatasetNotFound(ds)
            pds_row = self._find_row_with(rows, ds, exact_dataset=True)
            if pds_row is None:
                self._return_to_ispf_primary()
                raise DatasetNotFound(ds)

            # Step 4: M line command on the PDS row.
            client.moveTo(pds_row, 2)
            client.sendText("M")
            client.sendEnter()
            time.sleep(0.6)
            try:
                client.waitForField()
            except Exception:
                pass

            # Step 5: locate member row on the member list. PDS may have
            # many pages of members; use the ISPF LOCATE primary command to
            # jump the visible window to the target member rather than
            # scrolling page-by-page.
            rows = normalize_screen(self._session.get_raw_screen())
            if self._mentions_not_found(rows) or self._screen_says_empty_member_list(rows):
                self._session.send_aid("PF3")
                time.sleep(0.3)
                self._session.send_aid("PF3")
                time.sleep(0.3)
                self._return_to_ispf_primary()
                raise DatasetNotFound(pds_member)

            member_row = self._find_row_with(rows, member, exact_member=True)
            if member_row is None:
                # Try LOCATE <member> on the Command ===> line.
                self._issue_member_list_locate(member)
                time.sleep(0.4)
                try:
                    client.waitForField()
                except Exception:
                    pass
                rows = normalize_screen(self._session.get_raw_screen())
                member_row = self._find_row_with(rows, member, exact_member=True)

            if member_row is None:
                self._session.send_aid("PF3")
                time.sleep(0.3)
                self._session.send_aid("PF3")
                time.sleep(0.3)
                self._return_to_ispf_primary()
                raise DatasetNotFound(pds_member)

            # Step 6: B line command on the member row → BROWSE.
            # ISPF member-list panels show a 9-char input field starting at col 3
            # (rendered as nine underscores: ``_________``). Cursor must land
            # inside it; col 2 is part of the protected leading-margin attribute.
            client.moveTo(member_row, 3)
            client.sendText("B")
            client.sendEnter()
            time.sleep(0.7)
            try:
                client.waitForField()
            except Exception:
                pass

            # Step 7: capture BROWSE content, paging with PF8.
            content_lines: list[str] = []
            self._collect_browse_data(content_lines)

            # Step 8: PF3 × 3 back out (BROWSE → MemberList → DSLIST).
            for _ in range(3):
                self._session.send_aid("PF3")
                time.sleep(0.3)
        self._return_to_ispf_primary()
        return "\n".join(content_lines)

    def _issue_member_list_locate(self, member: str) -> None:
        """Type ``LOCATE <member>`` on the member-list Command ===> line.

        ISPF's LOCATE primary command on a member-list panel scrolls the
        list to make the named member visible. Used by read_member when
        the target member is not on the initial page of the list.
        """
        rows = normalize_screen(self._session.get_raw_screen())
        client = self._session._client
        assert client is not None
        for r, line in enumerate(rows, start=1):
            idx = line.find("Command ===>")
            if idx < 0:
                continue
            col = idx + len("Command ===>") + 2  # 1-based col after "===> "
            client.moveTo(r, col)
            client.delField()
            client.sendText(f"LOCATE {member.upper()}")
            client.sendEnter()
            return
        # No command line found — try a blunt sendText fallback.
        client.sendText(f"LOCATE {member.upper()}")
        client.sendEnter()

    def _fill_process_option_field(self, value: str) -> None:
        """Fill the ``Process Option . . . .`` field on the log-disposition panel."""
        self._fill_dot_leader_field("Process Option", value)

    def _fill_dot_leader_field(self, label: str, value: str) -> None:
        """Find a `<label> . . .` style field on the current panel and type ``value``."""
        rows = normalize_screen(self._session.get_raw_screen())
        client = self._session._client
        assert client is not None
        for r, line in enumerate(rows, start=1):
            idx = line.find(label)
            if idx < 0:
                continue
            tail = line[idx + len(label):]
            m = re.search(r"(?:\s\.)+\s", tail)
            if not m:
                offset = idx + len(label)
                while offset < len(line) and line[offset] == " ":
                    offset += 1
                col = offset + 1
            else:
                col = idx + len(label) + m.end() + 1
            client.moveTo(r, col)
            client.delField()
            client.sendText(value)
            return
        raise RuntimeError(f"field {label!r} not found on current panel")

    def _wait_for_dslist_entry_panel(self, *, timeout: float = 8.0) -> str:
        """Block until the DSLIST entry panel appears under any supported title.

        Returns the matched title for diagnostics. Raises RuntimeError with the
        actual top-of-screen text if no known flavor materializes — that error
        message is the breadcrumb a future contributor will need when porting
        to yet another ISPF distribution.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self._session._client.waitForField()  # type: ignore[union-attr]
            except Exception:
                pass
            screen = self._session.get_raw_screen()
            for title in _DSLIST_TITLE_MARKERS:
                if title in screen:
                    return title
            time.sleep(0.25)
        top = normalize_screen(self._session.get_raw_screen())[:6]
        raise RuntimeError(
            "=3.4 did not reach a known DSLIST entry panel "
            f"(searched titles: {list(_DSLIST_TITLE_MARKERS)}). Top of screen:\n"
            + "\n".join(top)
        )

    def _fill_3_4_dsname_level(self, value: str) -> None:
        """Fill the dataset-prefix field on the ISPF 3.4 entry panel.

        Supports both IBM PDF (`Dsname Level . . .` + dot-leader marker) and
        Rocket RFE (`Data set name prefix ==>` + arrow marker). Probes label
        strings in order; first match wins.
        """
        rows = normalize_screen(self._session.get_raw_screen())
        client = self._session._client
        assert client is not None
        for r, line in enumerate(rows, start=1):
            for label in _DSLIST_FIELD_LABELS:
                idx = line.find(label)
                if idx < 0:
                    continue
                col = self._field_input_col(line, idx + len(label))
                client.moveTo(r, col)
                client.delField()
                client.sendText(value.upper())
                return
        joined = " ".join(rows[:3])[:240]
        raise RuntimeError(
            "DSLIST entry-field label not found on screen "
            f"(searched labels: {list(_DSLIST_FIELD_LABELS)}). Top: {joined!r}"
        )

    @staticmethod
    def _field_input_col(line: str, after: int) -> int:
        """1-based column where input begins right after a label at ``after``.

        Handles three label-suffix styles:
          * dot-leader (``Label . . . <input>``)  — IBM PDF
          * arrow marker (``Label ===> <input>`` or ``==>``)  — RFE / command lines
          * plain whitespace (fallback)
        """
        tail = line[after:]
        arrow = re.match(r"\s*=+>\s*", tail)
        if arrow:
            return after + arrow.end() + 1
        dot = re.match(r"(?:\s\.)+\s", tail)
        if dot:
            return after + dot.end() + 1
        # plain whitespace
        i = 0
        while i < len(tail) and tail[i] == " ":
            i += 1
        return after + i + 1

    def _ensure_at_ispf_primary(self) -> None:
        for _ in range(14):
            rows = normalize_screen(self._session.get_raw_screen())
            upper = " ".join(rows).upper()
            if "ISPF PRIMARY OPTION MENU" in upper:
                if "LICENSED MATERIALS" in upper or "PROPERTY OF IBM" in upper:
                    self._session.send_aid("ENTER")
                    time.sleep(0.3)
                    continue
                return
            if "SPECIFY DISPOSITION OF LOG" in upper or "LOG DATA SET DISPOSITION" in upper:
                # ISPF =X log-disposition panel. Clear any stale invalid value
                # in the Process Option field with PF3, then write "2"
                # (delete without printing) and ENTER to dismiss cleanly.
                if "INVALID" in upper:
                    self._session.send_aid("PF3")
                    time.sleep(0.4)
                self._fill_process_option_field("2")
                self._session.send_aid("ENTER")
                time.sleep(0.5)
                continue
            if any(line.strip() == _TSO_READY_LINE for line in rows):
                self._session.send_text("ISPF")
                self._session.send_aid("ENTER")
                if not self._session.wait_for_text("Primary Option", timeout=10):
                    time.sleep(0.5)
                continue
            self._session.send_aid("PF3")
            time.sleep(0.3)
        raise RuntimeError("could not reach ISPF Primary Option Menu")

    def _return_to_ispf_primary(self) -> None:
        try:
            self._ensure_at_ispf_primary()
        except Exception:  # pragma: no cover
            pass

    def _collect_browse_data(self, out: list[str]) -> None:
        """Page through an ISPF BROWSE panel with PF8, capturing data lines.

        Each iteration: extract content rows (filtering BROWSE chrome and the
        Top/Bottom-of-Data dividers), then PF8 to scroll one screen forward.
        Stops when the screen signature stops changing, the bottom-of-data
        divider appears, or the safety cap is reached.
        """
        last_signature: str | None = None
        for _ in range(self._cfg.dataset.max_scrape_pages):
            rows = normalize_screen(self._session.get_raw_screen())
            sig = "|".join(r.rstrip() for r in rows)
            if sig == last_signature:
                break
            self._extract_browse_data_lines(rows, out)
            last_signature = sig
            if self._at_browse_bottom(rows):
                break
            self._session.send_aid("PF8")
            time.sleep(0.25)

    @staticmethod
    def _at_browse_bottom(rows: Iterable[str]) -> bool:
        for line in rows:
            up = line.upper()
            if "BOTTOM OF DATA" in up or "END OF DATA" in up or "**END**" in up:
                return True
        return False

    _FKEY_FOOTER_RE = re.compile(r"\bF\d{1,2}\s*=")
    _DIVIDER_CHARS = frozenset("-= ")

    @classmethod
    def _is_browse_chrome(cls, line: str) -> bool:
        """True for ISPF BROWSE panel chrome rows (title, command line, ruler,
        Top/Bottom-of-Data dividers, status footer, function-key legend).
        """
        stripped = line.strip()
        if not stripped:
            return True
        upper = stripped.upper()
        if upper.startswith("BROWSE"):
            return True
        if upper.startswith("COMMAND ===>") or upper.startswith("COMMAND==="):
            return True
        if "TOP OF DATA" in upper or "BOTTOM OF DATA" in upper or "END OF DATA" in upper:
            return True
        # Asterisk divider line (banner of asterisks).
        if set(stripped) <= {"*", " "} and stripped.count("*") >= 5:
            return True
        # Column ruler `----+----1----+----2`.
        if re.match(r"^[\-+0-9]+$", stripped.replace(" ", "")) and stripped.count("+") >= 2:
            return True
        # Pure-dash divider line.
        if set(stripped) <= cls._DIVIDER_CHARS and stripped.count("-") >= 20:
            return True
        # Menu action bar at top of newer BROWSE panels.
        if upper.startswith("MENU ") and "HELP" in upper:
            return True
        # Function-key footer — two or more ``Fn=`` tokens on one line.
        if len(cls._FKEY_FOOTER_RE.findall(upper)) >= 2:
            return True
        # Caption tail like "Line 00000000 Col 001 080".
        if re.search(r"\bLINE \d+\b", upper) and "COL" in upper:
            return True
        return False

    @classmethod
    def _extract_browse_data_lines(cls, rows: Iterable[str], out: list[str]) -> None:
        """Capture content lines from an ISPF BROWSE panel.

        BROWSE on z/OS 1.10 does NOT prefix data rows with line numbers (that
        format is EDIT/VIEW). Each data row is the raw record. We filter chrome
        rows by structure and append the rest as-is (trailing spaces stripped).
        """
        for line in rows:
            if cls._is_browse_chrome(line):
                continue
            out.append(line.rstrip())

    @staticmethod
    def _find_row_with(
        rows: Iterable[str],
        target: str,
        *,
        exact_dataset: bool = False,
        exact_member: bool = False,
    ) -> int | None:
        """Return the 1-based row index of the first matching row.

        ``exact_dataset``: matches when the first whitespace-delimited token of
        the row equals the target (DSLIST result panel layout).

        ``exact_member``: matches when EITHER the first token equals the target
        OR the row begins with a line-command placeholder (underscores) followed
        by the target as the next token (ISPF member-list panel layout).

        Otherwise falls back to substring match.
        """
        upper_target = target.strip().upper().strip("'")
        for r, line in enumerate(rows, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            tokens = stripped.split()
            first = tokens[0].upper()
            if exact_dataset and first == upper_target:
                return r
            if exact_member:
                if first == upper_target:
                    return r
                if len(tokens) >= 2 and tokens[1].upper() == upper_target:
                    return r
                continue
            if not (exact_dataset or exact_member) and upper_target in line.upper():
                return r
        return None

    @staticmethod
    def _screen_says_empty_member_list(rows: Iterable[str]) -> bool:
        joined = " ".join(rows).upper()
        return "NO MEMBERS" in joined or "EMPTY DATA SET" in joined

    def get_dataset_info(self, dataset: str) -> DatasetInfo:
        dataset = dataset.strip().upper().strip("'")
        with self._lock:
            self._session.ensure_connected()
            output = self._run_tso_command(f"LISTDS '{dataset}'")
        if self._mentions_not_found(output):
            raise DatasetNotFound(dataset)
        return self._parse_listds(dataset, output)

    # ── write path: JCL + SUBMIT * ──────────────────────────────────────
    def put_member(self, pds_member: str, content: str) -> None:
        """Write ``content`` to a PDS member via inline IEBGENER JCL.

        Implementation: build SYSUT1=DATA/DLM=$$ JCL targeting
        ``dataset(member)``, submit via TSO ``SUBMIT *``, poll ``STATUS``
        until on the output queue, fetch the spool, verify RC==0, purge.
        """
        ds, member = self._split_pds_member(pds_member)
        if not member:
            raise ValueError("put_member requires PDS.NAME(MEMBER)")
        jobname = make_jobname(userid=self._session.userid)
        jcl = build_iebgener_jcl(jobname, ds, member, content)
        self._submit_and_verify(jcl, op=f"IEBGENER write {pds_member}")

    def delete_member(self, pds_member: str) -> None:
        """Remove a PDS member via inline IEBUPDTE ``./ DELETE`` JCL."""
        ds, member = self._split_pds_member(pds_member)
        if not member:
            raise ValueError("delete_member requires PDS.NAME(MEMBER)")
        jobname = make_jobname(userid=self._session.userid)
        jcl = build_iebupdte_delete_jcl(jobname, ds, member)
        self._submit_and_verify(jcl, op=f"IEBUPDTE delete {pds_member}")

    def _submit_and_verify(self, jcl: str, *, op: str) -> None:
        writer = JclWriter(self._session, self._cfg, self._ensure_at_tso_ready)
        with self._lock:
            self._session.ensure_connected()
            jobid = writer.submit_jcl(jcl)
            try:
                status = writer.wait_for_completion(jobid, timeout=60.0)
            except JclWaitTimeout:
                # Try to fetch what's available; the job may have JCL-erred.
                result = writer.fetch_output(jobid)
                writer.purge_output(jobid)
                raise JclSubmitError(
                    f"{op}: job {jobid} timed out before reaching output queue.\n"
                    f"{result.text[:2000]}",
                    abend_code=result.abend,
                    rc=result.rc,
                )
            result = writer.fetch_output(jobid)
            writer.purge_output(jobid)
        if result.abend is not None:
            # Abend supersedes any RC=0 elsewhere in the spool.
            raise JclSubmitError(
                f"{op}: job {jobid} ABENDED {result.abend} "
                f"(status={status}, rc={result.rc}).\n{result.text[:2000]}",
                abend_code=result.abend,
                rc=result.rc,
            )
        if result.rc is None:
            # No RC parse is a verification failure, not a success. The
            # job got a JES id but we have no positive evidence the
            # actual work happened. Callers up the stack do a read-back
            # check (write_tools._apply_change) which converts this into
            # a WriteVerificationFailed when the host-side state
            # didn't change. We surface the spool tail so the audit log
            # has something to inspect.
            raise JclSubmitError(
                f"{op}: job {jobid} status={status} but no return code found in spool. "
                f"Spool likely purged before retrieval — write outcome unverifiable from JES.\n"
                f"{result.text[:2000]}",
                rc=None,
            )
        if result.rc != 0:
            raise JclSubmitError(
                f"{op}: job {jobid} returned RC={result.rc}.\n{result.text[:2000]}",
                rc=result.rc,
            )

    # ── TSO command runner ──────────────────────────────────────────────
    def _run_tso_command(self, command: str) -> list[str]:
        """Issue ``command`` at TSO READY, page through any '***' prompts, collect
        all output rows, and return the session back to TSO READY when done.

        The session is parked at ISPF when this is called (typical post-login
        state). We drop to TSO via the ISPF ``TSO`` command-line escape from the
        Primary panel, then return with ``RETURN`` afterwards.
        """
        self._ensure_at_tso_ready()
        client = self._session._client
        assert client is not None

        client.sendText(command)
        client.sendEnter()
        output: list[str] = []
        last_signature: str | None = None
        for _ in range(self._cfg.dataset.max_scrape_pages):
            time.sleep(0.4)
            try:
                client.waitForField()
            except Exception:
                pass
            rows = normalize_screen(client.getScreen() or "")
            sig = "|".join(r.rstrip() for r in rows)
            if sig == last_signature:
                break
            output.extend(rows)
            last_signature = sig
            # If the screen ends in the "***" continuation prompt, press ENTER to scroll.
            if self._has_more_prompt(rows):
                client.sendEnter()
                continue
            # If we've returned to TSO READY, we're done.
            if any(line.strip() == _TSO_READY_LINE for line in rows):
                break
        return output

    def _ensure_at_tso_ready(self) -> None:
        """Drive the session from any state to a TSO READY prompt."""
        for _ in range(12):
            rows = normalize_screen(self._session.get_raw_screen())
            if any(line.strip() == _TSO_READY_LINE for line in rows):
                return
            upper = " ".join(rows).upper()
            # A TSO "REENTER THIS OPERAND" recovery prompt from a prior bad
            # command — send the abort attention key. PA1 cleans up most TSO
            # prompt states without committing the bad input.
            if (
                "IKJ56703A REENTER" in upper
                or "IKJ56700A ENTER" in upper
                or "IKJ56718A REENTER" in upper
                or "IKJ56702I INVALID" in upper
            ):
                self._session.send_aid("PA1")
                time.sleep(0.3)
                continue
            if "ISPF PRIMARY OPTION MENU" in upper:
                # Exit ISPF via =X (saves log/list defaults).
                self._session.send_text("=X")
                self._session.send_aid("ENTER")
                time.sleep(0.5)
                continue
            if "SPECIFY DISPOSITION OF LOG" in upper or "LOG DATA SET" in upper:
                self._session.send_aid("ENTER")
                time.sleep(0.4)
                continue
            if "LICENSED MATERIALS" in upper or "PROPERTY OF IBM" in upper:
                self._session.send_aid("ENTER")
                time.sleep(0.3)
                continue
            # Some other ISPF panel: step back with PF3.
            self._session.send_aid("PF3")
            time.sleep(0.3)
        raise RuntimeError("could not reach TSO READY prompt")

    @staticmethod
    def _has_more_prompt(rows: Iterable[str]) -> bool:
        last_nonblank = ""
        for line in rows:
            stripped = line.strip()
            if stripped:
                last_nonblank = stripped
        return last_nonblank == _MORE_PROMPT or last_nonblank.endswith(_MORE_PROMPT)

    @staticmethod
    def _mentions_not_found(rows: Iterable[str]) -> bool:
        joined = " ".join(rows).upper()
        return any(m in joined for m in _NOT_FOUND_MARKERS)

    # ── parsers ─────────────────────────────────────────────────────────
    @staticmethod
    def _extract_dataset_names_listc(rows: Iterable[str], prefix: str = "") -> list[str]:
        """LISTC output rows look like ``NONVSAM ------- ADCDC.TEST``.

        We pull all dotted-qualifier identifiers and dedupe, optionally filtered
        by ``prefix`` (the un-wildcarded portion of the user's pattern).
        """
        out: list[str] = []
        seen: set[str] = set()
        for line in rows:
            for match in _DATASET_NAME_RE.finditer(line.upper()):
                name = match.group(1)
                if prefix and not name.startswith(prefix):
                    continue
                if name in seen:
                    continue
                # Filter obvious non-dataset tokens.
                if name in {"DATA SET NAMES", "LISTC", "NONVSAM", "READY"}:
                    continue
                seen.add(name)
                out.append(name)
        return out

    @staticmethod
    def _extract_member_names(rows: Iterable[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        in_member_section = False
        for line in rows:
            text = line.rstrip()
            if not text:
                continue
            upper = text.strip().upper()
            if upper.startswith("--MEMBERS--") or upper == "--MEMBERS--":
                in_member_section = True
                continue
            if not in_member_section:
                continue
            if upper.startswith("READY") or upper.startswith("***"):
                in_member_section = False
                continue
            # Each member line: leading whitespace then one member name per column;
            # member panels print multiple members per row.
            for tok in upper.split():
                if _MEMBER_NAME_RE.match(tok) and tok not in seen:
                    seen.add(tok)
                    out.append(tok)
        return out

    @staticmethod
    def _extract_printds_body(rows: Iterable[str]) -> str:
        """PRINTDS dumps member text bracketed by READY prompts and possibly a
        leading banner.  Drop READY / *** lines and the LRECL banner; keep the
        rest verbatim, preserving order and blanks within the body.
        """
        body: list[str] = []
        started = False
        for line in rows:
            stripped = line.rstrip()
            upper = stripped.strip().upper()
            if upper == "READY":
                if started:
                    break
                continue
            if upper == "***":
                continue
            if upper.startswith("DATA SET ") and "PRINTED" in upper:
                continue
            # Skip TSO command echo line.
            if not started and "PRINTDS" in upper:
                started = True
                continue
            if not started and upper.startswith("LISTDS") or upper.startswith("LISTC"):
                continue
            if started:
                body.append(stripped)
        # Trim leading/trailing blank lines.
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        return "\n".join(body)

    @staticmethod
    def _parse_listds(dataset: str, rows: Iterable[str]) -> DatasetInfo:
        info = DatasetInfo(name=dataset)
        # LISTDS output:
        #   ADCD.Z110S.PROCLIB
        #   --RECFM-LRECL-BLKSIZE-DSORG
        #     FB    80    27920   PO
        #   --VOLUMES--
        #     VPMVSA
        next_is_dcb = False
        next_is_vol = False
        for line in rows:
            text = line.strip()
            if not text:
                continue
            upper = text.upper()
            if upper.startswith("--RECFM"):
                next_is_dcb = True
                continue
            if next_is_dcb:
                parts = upper.split()
                if len(parts) >= 4:
                    info.recfm = parts[0]
                    info.lrecl = parts[1]
                    info.blksize = parts[2]
                    info.dsorg = parts[3]
                next_is_dcb = False
                continue
            if upper.startswith("--VOLUMES--"):
                next_is_vol = True
                continue
            if next_is_vol:
                info.volume = upper.split()[0]
                next_is_vol = False
        return info

    @staticmethod
    def _split_pds_member(value: str) -> tuple[str, str]:
        value = value.strip().strip("'")
        m = _PDS_MEMBER_RE.match(value)
        if not m:
            raise ValueError(
                f"pds_member must be of form PDS.NAME(MEMBER); got {value!r}"
            )
        return m.group(1).upper(), m.group(2).upper()
