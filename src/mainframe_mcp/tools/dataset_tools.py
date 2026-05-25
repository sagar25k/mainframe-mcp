"""Dataset reading tools.

Routes to FTP or ISPF-scrape backend based on ``config.dataset.transport``. ISPF
backend requires the active TN3270 session to be logged in to ISPF; FTP backend
uses its own port-21 connection and is independent of the TN3270 session.
"""
from __future__ import annotations

from ..core.ftp_client import DatasetNotFound
from ..runtime import get_runtime, tool_wrapper

_MAX_MEMBER_BYTES = 256_000  # ~256 KB safety cap on a single read


def _ispf_active() -> bool:
    rt = get_runtime()
    return rt.datasets.active_name == "ispf"


@tool_wrapper("list_datasets", arg_keys=("pattern",))
def list_datasets(pattern: str) -> str:
    """List MVS datasets whose name matches ``pattern`` (e.g. ``ADCDC.*``).

    Uses ISPF 3.4 or z/OS FTP depending on ``config.dataset.transport``. With
    the ISPF transport, the TN3270 session must already be logged in.

    Args:
        pattern: Fully-qualified dataset name with wildcards (``*`` matches any qualifier).
    """
    if not pattern.strip():
        return "REFUSED: pattern is required"
    rt = get_runtime()
    try:
        names = rt.datasets.list_datasets(pattern)
    except DatasetNotFound:
        return f"no datasets match {pattern!r}"
    if not names:
        return f"no datasets match {pattern!r}"
    return f"transport={rt.datasets.active_name} matches={len(names)}\n" + "\n".join(names)


@tool_wrapper("list_members", arg_keys=("pds",))
def list_members(pds: str) -> str:
    """List members of a PDS (e.g. ``ADCDC.SOURCE.COBOL``).

    Args:
        pds: PDS dataset name without trailing ``(*)``.
    """
    if not pds.strip():
        return "REFUSED: pds is required"
    rt = get_runtime()
    try:
        names = rt.datasets.list_members(pds)
    except DatasetNotFound:
        return f"ERROR: PDS not found: {pds}"
    if not names:
        return f"(no members in {pds})"
    return f"transport={rt.datasets.active_name} members={len(names)}\n" + "\n".join(names)


@tool_wrapper("read_member", arg_keys=("pds_member",))
def read_member(pds_member: str) -> str:
    """Read a PDS member as text.

    Args:
        pds_member: ``PDS.NAME(MEMBER)`` form.
    """
    if not pds_member.strip():
        return "REFUSED: pds_member is required"
    rt = get_runtime()
    try:
        content = rt.datasets.read_member(pds_member)
    except DatasetNotFound:
        return f"ERROR: member not found: {pds_member}"
    if len(content) > _MAX_MEMBER_BYTES:
        truncated = content[:_MAX_MEMBER_BYTES]
        return (
            f"WARNING: member exceeds {_MAX_MEMBER_BYTES} bytes; truncated.\n\n{truncated}"
        )
    return content


@tool_wrapper("get_dataset_info", arg_keys=("dataset",))
def get_dataset_info(dataset: str) -> str:
    """Return DCB attributes (RECFM, LRECL, BLKSIZE, DSORG, volume) for a dataset.

    Args:
        dataset: Fully-qualified dataset name.
    """
    if not dataset.strip():
        return "REFUSED: dataset is required"
    rt = get_runtime()
    try:
        info = rt.datasets.get_dataset_info(dataset)
    except DatasetNotFound:
        return f"ERROR: dataset not found: {dataset}"
    return (
        f"transport={rt.datasets.active_name}\n"
        f"name={info.name}\n"
        f"volume={info.volume}\n"
        f"dsorg={info.dsorg}\n"
        f"recfm={info.recfm}\n"
        f"lrecl={info.lrecl}\n"
        f"blksize={info.blksize}\n"
        f"used={info.used}"
    )
