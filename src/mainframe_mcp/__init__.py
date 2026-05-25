"""mainframe-mcp: MCP servers for IBM z/OS access via TN3270 + FTP."""
from __future__ import annotations

import logging
import os
from pathlib import Path

__version__ = "0.1.0"

_LOG_INITIALIZED = False


def configure_logging(level: str | None = None, path: str | None = None) -> logging.Logger:
    global _LOG_INITIALIZED
    logger = logging.getLogger("mainframe_mcp")
    if _LOG_INITIALIZED:
        return logger

    lvl_name = (level or os.environ.get("MAINFRAME_LOG_LEVEL") or "INFO").upper()
    lvl = getattr(logging, lvl_name, logging.INFO)
    logger.setLevel(lvl)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    stderr = logging.StreamHandler()
    stderr.setFormatter(fmt)
    logger.addHandler(stderr)

    if path:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(path, encoding="utf-8")
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        except OSError:
            logger.warning("could not open log file %s", path)

    logger.propagate = False
    _LOG_INITIALIZED = True
    return logger
