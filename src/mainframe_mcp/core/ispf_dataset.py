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
from .screen_parser import normalize_screen
from .session import MainframeSession

logger = logging.getLogger("mainframe_mcp.ispf_dataset")

_DATASET_NAME_RE = re.compile(
    r"\b([A-Z@#$][A-Z0-9@#$\-]{0,7}(?:\.[A-Z@#$][A-Z0-9@#$\-]{0,7}){1,21})\b"
)
_MEMBER_NAME_RE = re.compile(r"^[A-Z@#$][A-Z0-9@#$]{0,7}$")
_PDS_MEMBER_RE = re.compile(r"^([A-Z0-9@#$.]+)\(([A-Z0-9@#$]+)\)$", re.IGNORECASE)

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
        """Read a PDS member via TSO BROWSE → ISPEXEC fallback chain.

        Three strategies in order:
          1. TSO ``ISPSTART CMD(BROWSE 'ds(member)')`` from a fresh READY prompt.
             Opens an ISPF Browse panel; F8 paginate, F3 exit.
          2. From inside ISPF, option ``6`` + ``ISPEXEC BROWSE``.
          3. Last resort: ISPF View Entry Panel with Tab navigation (brittle).

        The ISPF Browse panel ALWAYS prefixes each content row with a 6-digit
        line number, so scraping is unambiguous once we reach it.
        """
        ds, member = self._split_pds_member(pds_member)
        dsn_member = f"'{ds}({member})'"
        with self._lock:
            self._session.ensure_connected()
            content_lines = self._try_read_via_ispstart(dsn_member)
            if not content_lines:
                content_lines = self._try_read_via_option6(dsn_member)
            if not content_lines:
                content_lines = self._try_read_via_view_entry(ds, member)
            if not content_lines:
                # Last screen may indicate not-found; surface as DatasetNotFound.
                rows = normalize_screen(self._session.get_raw_screen())
                if self._mentions_not_found(rows):
                    self._return_to_ispf_primary()
                    raise DatasetNotFound(pds_member)
                self._return_to_ispf_primary()
                raise RuntimeError(
                    f"could not browse {pds_member} via ISPSTART, option 6, or View Entry"
                )
        self._return_to_ispf_primary()
        return "\n".join(content_lines)

    def _try_read_via_ispstart(self, dsn_member: str) -> list[str]:
        """Strategy 1: drop to TSO READY, run ISPSTART CMD(BROWSE ...)."""
        try:
            self._ensure_at_tso_ready()
        except Exception:
            return []
        client = self._session._client
        assert client is not None
        client.sendText(f"ISPSTART CMD(BROWSE {dsn_member})")
        client.sendEnter()
        time.sleep(1.5)
        try:
            client.waitForField()
        except Exception:
            pass
        rows = normalize_screen(client.getScreen() or "")
        joined = " ".join(rows).upper()
        if "COMMAND ISPSTART NOT FOUND" in joined or "INVALID" in joined and "ISPSTART" in joined:
            return []
        if self._mentions_not_found(rows):
            return []
        # Expect a BROWSE-style panel now.
        out: list[str] = []
        self._collect_browse_content(out)
        # Exit BROWSE then ISPF.
        self._session.send_aid("PF3")
        time.sleep(0.4)
        self._session.send_aid("PF3")
        time.sleep(0.4)
        return out

    def _try_read_via_option6(self, dsn_member: str) -> list[str]:
        """Strategy 2: from ISPF Primary, =6 + ISPEXEC BROWSE."""
        try:
            self._ensure_at_ispf_primary()
        except Exception:
            return []
        self._session.send_text("=6")
        self._session.send_aid("ENTER")
        time.sleep(0.6)
        client = self._session._client
        assert client is not None
        client.sendText(f"ISPEXEC BROWSE DATASET({dsn_member})")
        client.sendEnter()
        time.sleep(1.5)
        try:
            client.waitForField()
        except Exception:
            pass
        rows = normalize_screen(client.getScreen() or "")
        joined = " ".join(rows).upper()
        if "INVALID" in joined and "ISPEXEC" in joined:
            self._session.send_aid("PF3")
            return []
        if self._mentions_not_found(rows):
            self._session.send_aid("PF3")
            return []
        out: list[str] = []
        self._collect_browse_content(out)
        self._session.send_aid("PF3")
        time.sleep(0.4)
        self._session.send_aid("PF3")
        time.sleep(0.4)
        return out

    def _try_read_via_view_entry(self, ds: str, member: str) -> list[str]:
        """Strategy 3 (legacy): drive the View Entry Panel via Tab navigation."""
        try:
            self._ensure_at_ispf_primary()
        except Exception:
            return []
        self._session.send_text("=1")
        self._session.send_aid("ENTER")
        if not self._session.wait_for_text("View Entry Panel", timeout=8):
            return []
        try:
            self._fill_view_entry_name(f"{ds}({member})")
        except Exception:
            return []
        self._session.send_aid("ENTER")
        time.sleep(0.8)
        rows = normalize_screen(self._session.get_raw_screen())
        if self._mentions_not_found(rows):
            self._session.send_aid("PF3")
            return []
        out: list[str] = []
        self._collect_browse_content(out)
        self._session.send_aid("PF3")
        time.sleep(0.4)
        return out

    def _fill_view_entry_name(self, value: str) -> None:
        """Use moveToFirstInputField + Tab to land on the Name field, then type."""
        client = self._session._client
        assert client is not None
        rows = normalize_screen(self._session.get_raw_screen())
        # Count the Group sub-fields on the panel to derive the right tab count.
        group_subfields = 1
        for line in rows:
            if line.lstrip().startswith("Group"):
                # Each `. . .` (three dots with spaces) is one sub-field.
                group_subfields = max(1, len(re.findall(r"\.\s*\.\s*\.", line)))
                break
        # Tab order on the View Entry Panel:
        #   Project (1), Group×N (1..N), Type, Member, Name ← target
        # moveToFirstInputField lands on Project, so tabs = N (groups) + 3.
        tabs_to_name = group_subfields + 3
        client.moveToFirstInputField()
        for _ in range(tabs_to_name):
            client.sendTab()
        client.delField()
        client.sendText(f"'{value.upper()}'")

    def _ensure_at_ispf_primary(self) -> None:
        for attempt in range(12):
            rows = normalize_screen(self._session.get_raw_screen())
            upper = " ".join(rows).upper()
            if "ISPF PRIMARY OPTION MENU" in upper:
                if "LICENSED MATERIALS" in upper or "PROPERTY OF IBM" in upper:
                    self._session.send_aid("ENTER")
                    time.sleep(0.3)
                    continue
                return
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

    def _collect_browse_content(self, out: list[str]) -> None:
        """Capture View/Browse panel content paging with F8 until BOTTOM OF DATA."""
        last_signature: str | None = None
        for _ in range(self._cfg.dataset.max_scrape_pages):
            rows = normalize_screen(self._session.get_raw_screen())
            sig = "|".join(r.rstrip() for r in rows)
            if sig == last_signature:
                break
            self._extract_browse_lines(rows, out)
            last_signature = sig
            if self._at_browse_bottom(rows):
                break
            self._session.send_aid("PF8")
            time.sleep(0.25)

    @staticmethod
    def _at_browse_bottom(rows: Iterable[str]) -> bool:
        for line in rows:
            up = line.upper()
            if "BOTTOM OF DATA" in up or "**END**" in up:
                return True
        return False

    @staticmethod
    def _extract_browse_lines(rows: Iterable[str], out: list[str]) -> None:
        """ISPF View/Browse rows have a 6-digit line number in cols 1-6 followed
        by a space then content.  Strip the prefix and append content.
        """
        for line in rows:
            stripped = line.rstrip()
            if len(stripped) >= 8 and stripped[:6].isdigit() and stripped[6] == " ":
                out.append(stripped[7:])

    def get_dataset_info(self, dataset: str) -> DatasetInfo:
        dataset = dataset.strip().upper().strip("'")
        with self._lock:
            self._session.ensure_connected()
            output = self._run_tso_command(f"LISTDS '{dataset}'")
        if self._mentions_not_found(output):
            raise DatasetNotFound(dataset)
        return self._parse_listds(dataset, output)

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
        for attempt in range(12):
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
