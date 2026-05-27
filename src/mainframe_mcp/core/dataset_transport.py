"""Transport dispatcher: route dataset operations to FTP or ISPF scrape.

The active transport is chosen by ``config.dataset.transport`` (``ispf`` | ``ftp``).
When ``ftp`` is configured but the FTP control port is unreachable AND
``fallback_to_ispf`` is true, the dispatcher logs a warning and switches to ISPF
for the remainder of the process.
"""
from __future__ import annotations

import logging
from typing import Protocol

from ..config import Config
from .ftp_client import DatasetInfo, DatasetNotFound, MainframeFTP, is_ftp_reachable
from .ispf_dataset import IspfDatasetAdapter
from .session import MainframeSession

logger = logging.getLogger("mainframe_mcp.dataset_transport")


class DatasetBackend(Protocol):
    def list_datasets(self, pattern: str) -> list[str]: ...
    def list_members(self, pds: str) -> list[str]: ...
    def read_member(self, pds_member: str) -> str: ...
    def get_dataset_info(self, dataset: str) -> DatasetInfo: ...


class DatasetDispatcher:
    """Resolves the active dataset backend lazily and caches the decision."""

    def __init__(self, cfg: Config, session: MainframeSession, ftp: MainframeFTP) -> None:
        self._cfg = cfg
        self._session = session
        self._ftp = ftp
        self._ispf = IspfDatasetAdapter(session, cfg)
        self._active: DatasetBackend | None = None
        self._active_name: str = ""

    @property
    def active_name(self) -> str:
        return self._active_name or self._cfg.dataset.transport

    def _resolve(self) -> DatasetBackend:
        if self._active is not None:
            return self._active
        choice = (self._cfg.dataset.transport or "jcl").lower()
        if choice == "ftp":
            if is_ftp_reachable(
                self._cfg.mainframe.host,
                port=21,
                timeout=self._cfg.dataset.ftp_reachability_timeout,
            ):
                self._active = self._ftp
                self._active_name = "ftp"
            elif self._cfg.dataset.fallback_to_ispf:
                logger.warning(
                    "dataset.transport=ftp but FTP port unreachable; "
                    "falling back to JCL+SUBMIT writes / ISPF scrape reads"
                )
                self._active = self._ispf
                self._active_name = "jcl"
            else:
                raise RuntimeError(
                    f"FTP unreachable on {self._cfg.mainframe.host}:21 and fallback_to_ispf is false"
                )
        elif choice in ("ispf", "jcl"):
            # ISPF backend handles all four operations: reads via TSO LISTC /
            # LISTDS / ISPF 3.4 BROWSE, writes via JCL + SUBMIT *.
            self._active = self._ispf
            self._active_name = choice
        else:
            raise RuntimeError(
                f"unknown dataset.transport={choice!r}; expected one of: jcl, ispf, ftp"
            )
        return self._active

    # ── pass-through methods ────────────────────────────────────────────
    def list_datasets(self, pattern: str) -> list[str]:
        return self._resolve().list_datasets(pattern)

    def list_members(self, pds: str) -> list[str]:
        return self._resolve().list_members(pds)

    def read_member(self, pds_member: str) -> str:
        return self._resolve().read_member(pds_member)

    def get_dataset_info(self, dataset: str) -> DatasetInfo:
        return self._resolve().get_dataset_info(dataset)

    def put_member(self, pds_member: str, content: str) -> None:
        """Upload ``content`` to a PDS member via the active backend.

        FTP backend uses STOR. JCL backend submits an inline IEBGENER job
        via TSO ``SUBMIT *`` and waits for RC=0. The ``ispf`` transport is
        read-only and raises NotImplementedError here.
        """
        self._resolve()
        if self._active_name == "ispf":
            raise NotImplementedError(
                "dataset.transport=ispf is read-only; switch to 'jcl' or 'ftp' to write"
            )
        self._active.put_member(pds_member, content)  # type: ignore[union-attr]

    def delete_member(self, pds_member: str) -> None:
        self._resolve()
        if self._active_name == "ispf":
            raise NotImplementedError(
                "dataset.transport=ispf is read-only; switch to 'jcl' or 'ftp' to delete"
            )
        self._active.delete_member(pds_member)  # type: ignore[union-attr]

    def member_exists(self, pds_member: str) -> bool:
        """Quick post-write verification: True iff the named member is
        listed in the PDS right now. Used by write_tools to confirm the
        host-side state matches the requested change before declaring
        success.
        """
        from .ftp_client import DatasetNotFound

        try:
            ds, sep, member = pds_member.partition("(")
            if not sep or not member.endswith(")"):
                # Not a member spec — treat as dataset existence check.
                names = self.list_datasets(pds_member)
                return any(n.upper() == pds_member.strip().upper() for n in names)
            ds = ds.strip().strip("'")
            mem = member[:-1].strip().upper()
            members = self.list_members(ds)
        except DatasetNotFound:
            return False
        return any(m.upper() == mem for m in members)
