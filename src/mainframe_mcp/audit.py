"""SQLite-backed append-only audit log."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp TEXT NOT NULL,
  userid TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  arguments_json TEXT NOT NULL,
  outcome TEXT NOT NULL,
  details TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(timestamp);
CREATE INDEX IF NOT EXISTS idx_audit_tool ON audit(tool_name);
"""

_REDACT_KEYS = {"password", "pass", "passwd", "pwd", "secret", "token", "api_key", "apikey"}


def _redact(args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in args.items():
        if k.lower() in _REDACT_KEYS:
            out[k] = "***REDACTED***"
        elif isinstance(v, dict):
            out[k] = _redact(v)
        else:
            out[k] = v
    return out


class AuditLog:
    def __init__(self, path: str, userid: str) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._userid = userid or "unknown"
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._pending_id: int | None = None

    def set_userid(self, userid: str) -> None:
        self._userid = userid or "unknown"

    def log_call(self, tool_name: str, arguments: dict[str, Any]) -> int:
        ts = datetime.now(timezone.utc).isoformat()
        args_json = json.dumps(_redact(arguments), default=str)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO audit(timestamp, userid, tool_name, arguments_json, outcome, details)"
                " VALUES (?,?,?,?,?,?)",
                (ts, self._userid, tool_name, args_json, "pending", None),
            )
            self._conn.commit()
            rid = cur.lastrowid
            self._pending_id = rid
            return rid

    def log_outcome(self, outcome: str, details: str | None = None, row_id: int | None = None) -> None:
        rid = row_id if row_id is not None else self._pending_id
        if rid is None:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE audit SET outcome=?, details=? WHERE id=?",
                (outcome, details, rid),
            )
            self._conn.commit()
            if row_id is None:
                self._pending_id = None

    def close(self) -> None:
        with self._lock:
            self._conn.close()
