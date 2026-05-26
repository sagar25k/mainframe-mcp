from __future__ import annotations

import re

from mainframe_mcp.core.jcl_writer import (
    JclWriter,
    build_iebgener_jcl,
    build_iebupdte_delete_jcl,
    make_jobname,
)


# ── jobname ────────────────────────────────────────────────────────────────


def test_make_jobname_format():
    name = make_jobname()
    assert len(name) == 8
    assert name[0] == "W"
    assert re.fullmatch(r"W[0-9A-F]{7}", name) is not None


def test_make_jobname_uniqueness():
    names = {make_jobname() for _ in range(10)}
    # Two calls within the same millisecond can collide, but 10 in a row
    # should produce at least a handful of distinct names.
    assert len(names) >= 2


# ── IEBGENER JCL builder ───────────────────────────────────────────────────


def test_iebgener_jcl_template_structure():
    jcl = build_iebgener_jcl("W00ABCDE", "ADCDB.SOURCE.COBOL", "PAY001", "LINE 1\nLINE 2\n")
    assert "//W00ABCDE JOB" in jcl
    assert "EXEC PGM=IEBGENER" in jcl
    assert "//SYSPRINT DD  SYSOUT=*" in jcl
    assert "//SYSIN    DD  DUMMY" in jcl
    assert "//SYSUT1   DD  DATA,DLM=$$" in jcl
    assert "LINE 1" in jcl
    assert "LINE 2" in jcl
    # Closing $$ delimiter precedes SYSUT2.
    sysut2_idx = jcl.index("SYSUT2")
    close_idx = jcl.index("$$\n", 0, sysut2_idx + 200)
    assert close_idx < sysut2_idx
    assert "//SYSUT2   DD  DSN=ADCDB.SOURCE.COBOL(PAY001),DISP=SHR" in jcl
    assert jcl.endswith("//\n")


def test_iebgener_jcl_preserves_dot_slash_lines():
    """IEBGENER copies bytes literally — lines beginning with './ ADD' or
    similar must NOT be re-interpreted as IEBUPDTE control cards.
    """
    content = "./ ADD NAME=NOTACONTROL\nactual content\n"
    jcl = build_iebgener_jcl("W0123456", "ADCDB.X", "M", content)
    assert "./ ADD NAME=NOTACONTROL" in jcl
    assert "actual content" in jcl


def test_iebgener_jcl_handles_empty_content():
    jcl = build_iebgener_jcl("W0000001", "ADCDB.X", "M", "")
    assert "//SYSUT1   DD  DATA,DLM=$$" in jcl
    assert "//SYSUT2" in jcl


# ── IEBUPDTE delete JCL builder ────────────────────────────────────────────


def test_iebupdte_delete_jcl_template():
    jcl = build_iebupdte_delete_jcl("W0000002", "ADCDB.SOURCE.COBOL", "PAY001")
    assert "//W0000002 JOB" in jcl
    assert "EXEC PGM=IEBUPDTE,PARM=MOD" in jcl
    assert "//SYSUT1   DD  DSN=ADCDB.SOURCE.COBOL,DISP=SHR" in jcl
    assert "//SYSUT2   DD  DSN=ADCDB.SOURCE.COBOL,DISP=SHR" in jcl
    assert "./ DELETE NAME=PAY001" in jcl
    assert "/*" in jcl


# ── RC parser ──────────────────────────────────────────────────────────────


def test_parse_rc_finds_cond_code():
    rows = [
        " IEF142I W00ABCDE STEP1 - STEP WAS EXECUTED - COND CODE 0000",
    ]
    assert JclWriter._parse_rc(rows) == 0


def test_parse_rc_picks_max_when_multiple():
    rows = [
        " STEP1 COND CODE 0000",
        " IEBGENER MAXCC 0008",
    ]
    assert JclWriter._parse_rc(rows) == 8


def test_parse_rc_handles_return_code_variant():
    rows = [" PROGRAM RC=12"]
    assert JclWriter._parse_rc(rows) == 12


def test_parse_rc_none_when_absent():
    rows = [" some unrelated text", " more text"]
    assert JclWriter._parse_rc(rows) is None
