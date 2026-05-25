from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from mainframe_mcp.audit import AuditLog


def test_redacts_password(tmp_path: Path):
    db = tmp_path / "audit.sqlite"
    log = AuditLog(str(db), userid="ADCDB")
    rid = log.log_call("login", {"userid": "ADCDB", "password": "S3CRET!"})
    log.log_outcome("ok", "logged in", row_id=rid)
    log.close()

    rows = sqlite3.connect(str(db)).execute("SELECT * FROM audit").fetchall()
    assert len(rows) == 1
    args = json.loads(rows[0][4])
    assert args["password"] == "***REDACTED***"
    assert args["userid"] == "ADCDB"
    assert rows[0][5] == "ok"


def test_outcome_update(tmp_path: Path):
    log = AuditLog(str(tmp_path / "a.sqlite"), userid="X")
    rid = log.log_call("get_screen", {})
    log.log_outcome("error", "boom", row_id=rid)
    log.close()
    rows = sqlite3.connect(str(tmp_path / "a.sqlite")).execute(
        "SELECT outcome, details FROM audit"
    ).fetchall()
    assert rows[0] == ("error", "boom")
