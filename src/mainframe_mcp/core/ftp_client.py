"""z/OS FTP client wrapper for dataset listing and member I/O.

z/OS FTP exposes MVS datasets through the standard FTP protocol when SITE FILETYPE=SEQ
is set. Use TYPE A so the server translates EBCDIC ↔ ASCII on the wire.
"""
from __future__ import annotations

import io
import logging
import socket
import threading
from dataclasses import dataclass
from ftplib import FTP, error_perm
from typing import Iterable

import keyring

from ..config import Config


def is_ftp_reachable(host: str, port: int = 21, timeout: float = 4.0) -> bool:
    """Quick TCP probe; True if a connect succeeds within ``timeout`` seconds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False

logger = logging.getLogger("mainframe_mcp.ftp")

KEYRING_SERVICE = "mainframe-mcp"


class DatasetNotFound(Exception):
    """Raised when a dataset or PDS member is not present on the host."""


@dataclass(slots=True)
class DatasetInfo:
    name: str
    dsorg: str = ""
    recfm: str = ""
    lrecl: str = ""
    blksize: str = ""
    volume: str = ""
    used: str = ""


class MainframeFTP:
    """Persistent z/OS FTP control connection.

    All operations re-issue ``SITE FILETYPE=SEQ`` defensively; some servers reset
    site flags on transient errors.
    """

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._lock = threading.RLock()
        self._ftp: FTP | None = None
        self._userid: str = cfg.userid or ""

    # ── connection lifecycle ─────────────────────────────────────────────
    def is_connected(self) -> bool:
        with self._lock:
            return self._ftp is not None

    def connect(self) -> str:
        with self._lock:
            if self._ftp is not None:
                try:
                    self._ftp.voidcmd("NOOP")
                    return "ftp already connected"
                except Exception:
                    self._close_silently()

            if not self._userid:
                raise RuntimeError("MAINFRAME_USERID is not set; cannot start FTP session")

            password = keyring.get_password(KEYRING_SERVICE, self._userid)
            if not password:
                raise RuntimeError(
                    f"no password in keyring for {self._userid} (service '{KEYRING_SERVICE}')"
                )

            ftp = FTP()
            ftp.connect(
                host=self._cfg.mainframe.host,
                port=21,
                timeout=self._cfg.session.connect_timeout,
            )
            ftp.login(user=self._userid, passwd=password)
            ftp.sendcmd("SITE FILETYPE=SEQ")
            ftp.sendcmd("SITE SBSENDEOL=CRLF")
            ftp.sendcmd("TYPE A")
            self._ftp = ftp
            logger.info("FTP connected to %s as %s", self._cfg.mainframe.host, self._userid)
            return f"ftp connected to {self._cfg.mainframe.host} as {self._userid}"

    def ensure_connected(self) -> FTP:
        with self._lock:
            if self._ftp is None:
                self.connect()
            else:
                try:
                    self._ftp.voidcmd("NOOP")
                except Exception:
                    logger.debug("FTP control socket dead; reconnecting")
                    self._close_silently()
                    self.connect()
            assert self._ftp is not None
            return self._ftp

    def close(self) -> str:
        with self._lock:
            if self._ftp is None:
                return "ftp not connected"
            try:
                self._ftp.quit()
            except Exception:
                self._close_silently()
            self._ftp = None
            return "ftp disconnected"

    def _close_silently(self) -> None:
        if self._ftp is None:
            return
        try:
            self._ftp.close()
        except Exception:
            pass
        self._ftp = None

    # ── operations ──────────────────────────────────────────────────────
    def list_datasets(self, pattern: str) -> list[str]:
        """Return raw LIST lines for a dataset-name pattern (e.g. ``ADCDC.*``)."""
        ftp = self.ensure_connected()
        target = self._quote_dsn(pattern)
        with self._lock:
            try:
                ftp.sendcmd("SITE FILETYPE=SEQ")
            except Exception:
                pass
            lines: list[str] = []
            try:
                ftp.retrlines(f"LIST {target}", lines.append)
            except error_perm as e:
                if self._is_not_found(e):
                    return []
                raise
            return lines

    def list_members(self, pds: str) -> list[str]:
        """Return raw LIST lines for the members of a PDS."""
        ftp = self.ensure_connected()
        target = self._quote_dsn(f"{pds.strip().upper()}(*)")
        with self._lock:
            try:
                ftp.sendcmd("SITE FILETYPE=SEQ")
            except Exception:
                pass
            lines: list[str] = []
            try:
                ftp.retrlines(f"LIST {target}", lines.append)
            except error_perm as e:
                if self._is_not_found(e):
                    raise DatasetNotFound(pds) from e
                raise
            return lines

    def read_member(self, pds_member: str) -> str:
        """Fetch a PDS member as ASCII-translated text.

        ``pds_member`` may be ``PDS(MEMBER)`` or ``PDS.MEMBER``.
        """
        ftp = self.ensure_connected()
        target = self._quote_dsn(pds_member)
        with self._lock:
            try:
                ftp.sendcmd("SITE FILETYPE=SEQ")
            except Exception:
                pass
            try:
                ftp.sendcmd("TYPE A")
            except Exception:
                pass
            buf: list[str] = []
            try:
                ftp.retrlines(f"RETR {target}", buf.append)
            except error_perm as e:
                if self._is_not_found(e):
                    raise DatasetNotFound(pds_member) from e
                raise
            return "\n".join(buf)

    def get_dataset_info(self, dataset: str) -> DatasetInfo:
        """Look up DCB attributes by listing the dataset name."""
        lines = self.list_datasets(dataset)
        if not lines:
            raise DatasetNotFound(dataset)
        return self._parse_info_lines(dataset.strip().upper(), lines)

    def put_member(self, pds_member: str, content: str) -> None:
        """STOR ``content`` to a PDS member as ASCII (server translates to EBCDIC)."""
        ftp = self.ensure_connected()
        target = self._quote_dsn(pds_member)
        # Ensure trailing newline so the last record is preserved.
        body = content if content.endswith("\n") else content + "\n"
        buf = io.BytesIO(body.encode("utf-8"))
        with self._lock:
            try:
                ftp.sendcmd("SITE FILETYPE=SEQ")
            except Exception:
                pass
            try:
                ftp.sendcmd("TYPE A")
            except Exception:
                pass
            try:
                ftp.storlines(f"STOR {target}", buf)
            except error_perm as e:
                if self._is_not_found(e):
                    raise DatasetNotFound(pds_member) from e
                raise

    def delete_member(self, pds_member: str) -> None:
        """DELE a PDS member."""
        ftp = self.ensure_connected()
        target = self._quote_dsn(pds_member)
        with self._lock:
            try:
                ftp.sendcmd("SITE FILETYPE=SEQ")
            except Exception:
                pass
            try:
                ftp.delete(target)
            except error_perm as e:
                if self._is_not_found(e):
                    raise DatasetNotFound(pds_member) from e
                raise

    # ── helpers ─────────────────────────────────────────────────────────
    @staticmethod
    def _quote_dsn(name: str) -> str:
        """Quote a dataset name for the z/OS FTP server (fully-qualified)."""
        clean = name.strip()
        # Strip caller-supplied quotes; add canonical single quotes.
        if clean.startswith("'") and clean.endswith("'"):
            clean = clean[1:-1]
        return f"'{clean.upper()}'"

    @staticmethod
    def _is_not_found(err: error_perm) -> bool:
        text = str(err).upper()
        return any(
            marker in text
            for marker in ("NO DATA SETS FOUND", "550", "NO MEMBERS FOUND", "DATA SET NOT FOUND")
        )

    @staticmethod
    def _parse_info_lines(dataset: str, lines: Iterable[str]) -> DatasetInfo:
        # z/OS FTP `LIST` response header:
        #   Volume Unit    Referred Ext Used Recfm Lrecl BlkSz Dsorg Dsname
        header_idx = -1
        rows = list(lines)
        for i, line in enumerate(rows):
            if line.lstrip().upper().startswith("VOLUME"):
                header_idx = i
                break
        info = DatasetInfo(name=dataset)
        if header_idx == -1 or header_idx + 1 >= len(rows):
            return info
        cols = rows[header_idx + 1].split()
        # Typical layout: VOLSER UNIT DATE EXT USED RECFM LRECL BLKSIZE DSORG DSNAME
        if len(cols) >= 10:
            info.volume = cols[0]
            info.used = cols[4]
            info.recfm = cols[5]
            info.lrecl = cols[6]
            info.blksize = cols[7]
            info.dsorg = cols[8]
        return info
