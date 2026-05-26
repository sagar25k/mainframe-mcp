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
        choice = (self._cfg.dataset.transport or "ispf").lower()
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
                    "dataset.transport=ftp but FTP port unreachable; falling back to ISPF scrape"
                )
                self._active = self._ispf
                self._active_name = "ispf"
            else:
                raise RuntimeError(
                    f"FTP unreachable on {self._cfg.mainframe.host}:21 and fallback_to_ispf is false"
                )
        else:
            self._active = self._ispf
            self._active_name = "ispf"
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
        """Upload ``content`` to a PDS member. FTP only.

        Raises NotImplementedError if the active backend is ISPF — uploads
        through the ISPF Edit panel are not implemented in Phase 3.
        """
        backend = self._resolve()
        if not isinstance(backend, MainframeFTP):
            raise NotImplementedError(
                "ISPF transport does not implement put_member; "
                "set config.dataset.transport=ftp or use a host with port 21 open"
            )
        backend.put_member(pds_member, content)

    def delete_member(self, pds_member: str) -> None:
        backend = self._resolve()
        if not isinstance(backend, MainframeFTP):
            raise NotImplementedError(
                "ISPF transport does not implement delete_member; "
                "set config.dataset.transport=ftp or use a host with port 21 open"
            )
        backend.delete_member(pds_member)
