"""Dataset write-scope enforcement.

Every write tool calls ``check_write_allowed(dataset)`` as its first line. The
rules are deterministic and live in ``config.scope``:

  * ``allowed_datasets``     - glob patterns; dataset must match at least one
  * ``forbidden_patterns``   - glob patterns; dataset must NOT match any
  * ``read_only_patterns``   - subset of forbidden (more explicit message)

The matching is fnmatch-style with ``*`` matching any qualifier(s).
"""
from __future__ import annotations

import fnmatch
import logging
from typing import Iterable

from ..config import Config
from ..core.exceptions import PermissionDenied

logger = logging.getLogger("mainframe_mcp.permissions")


def _matches_any(dataset: str, patterns: Iterable[str]) -> str | None:
    upper = dataset.strip().strip("'").upper()
    for pat in patterns:
        if fnmatch.fnmatchcase(upper, pat.upper()):
            return pat
    return None


def check_write_allowed(dataset: str, cfg: Config) -> None:
    """Raise ``PermissionDenied`` if writing to ``dataset`` is not allowed.

    Order of checks:
      1. Forbidden patterns - hard block (e.g. SYS1.*).
      2. Read-only patterns - block with explicit "read-only" reason.
      3. Allowed patterns   - must match at least one.
    """
    if not dataset or not dataset.strip():
        raise PermissionDenied("dataset name is required")

    forbidden = cfg.scope.forbidden_patterns or []
    read_only = cfg.scope.read_only_patterns or []
    allowed = cfg.scope.allowed_datasets or []

    hit = _matches_any(dataset, forbidden)
    if hit:
        raise PermissionDenied(
            f"dataset {dataset} matches forbidden pattern {hit!r}"
        )

    hit = _matches_any(dataset, read_only)
    if hit:
        raise PermissionDenied(
            f"dataset {dataset} matches read-only pattern {hit!r}"
        )

    if not allowed:
        # Empty allow-list = nothing is allowed; explicit safety default.
        raise PermissionDenied(
            f"dataset {dataset} not in scope: scope.allowed_datasets is empty"
        )

    hit = _matches_any(dataset, allowed)
    if hit is None:
        raise PermissionDenied(
            f"dataset {dataset} does not match any scope.allowed_datasets pattern"
        )


def is_suggest_only(dataset: str, cfg: Config) -> bool:
    """Return True if ``dataset`` matches ``scope.suggest_only_patterns``."""
    return _matches_any(dataset, cfg.scope.suggest_only_patterns or []) is not None
