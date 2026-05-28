from __future__ import annotations

import re

import pytest

from mainframe_mcp.core.jcl_writer import (
    ABEND_SYNTHETIC_RC,
    ContentNotEncodable,
    DLM_CANDIDATES,
    JclWriter,
    build_iebgener_jcl,
    build_iebupdte_delete_jcl,
    make_jobname,
    select_dlm,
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


def test_make_jobname_userid_plus_one_char():
    """userid + exactly ONE char (TSO STATUS/OUTPUT/CANCEL rule).
    ADCDC (5) → 6-char jobname ADCDCx."""
    name = make_jobname(userid="ADCDC")
    assert len(name) == 6
    assert name.startswith("ADCDC")
    assert re.fullmatch(r"ADCDC[0-9A-Z]", name) is not None


def test_make_jobname_userid_7_chars_plus_one():
    name = make_jobname(userid="ABCDEFG")
    assert len(name) == 8
    assert name.startswith("ABCDEFG")
    assert re.fullmatch(r"ABCDEFG[0-9A-Z]", name) is not None


def test_make_jobname_userid_truncated_when_8_chars():
    """Userid >= 8 chars: truncate to 7 so userid+1 stays <= 8."""
    name = make_jobname(userid="ABCDEFGH")
    assert len(name) == 8
    assert name.startswith("ABCDEFG")  # truncated to 7
    assert re.fullmatch(r"ABCDEFG[0-9A-Z]", name) is not None


def test_make_jobname_never_exceeds_8():
    for uid in ("A", "ADCDC", "ABCDEFG", "ABCDEFGH", "TOOLONGUSERID"):
        assert len(make_jobname(userid=uid)) <= 8


def test_make_jobname_lowercases_uppercased():
    name = make_jobname(userid="adcdc")
    assert name.startswith("ADCDC")


def test_make_jobname_userid_blank_falls_back_to_w_prefix():
    assert make_jobname(userid="").startswith("W")
    assert make_jobname(userid="   ").startswith("W")
    assert make_jobname(userid=None).startswith("W")


def test_make_jobname_userid_uniqueness():
    names = {make_jobname(userid="ADCDC") for _ in range(10)}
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


# ── Bug #2: S-abend / U-abend ──────────────────────────────────────────────


def test_parse_abend_s0c7():
    rows = [
        " IEF142I W00ABCDE STEP1 - STEP WAS EXECUTED - COMP CODE S0C7",
    ]
    assert JclWriter._parse_abend(rows) == "S0C7"


def test_parse_abend_s013():
    rows = [" IEF453I JOB FAILED ABEND S013"]
    assert JclWriter._parse_abend(rows) == "S013"


def test_parse_abend_u4038():
    rows = [" IEF142I STEP1 - USER ABEND U4038"]
    assert JclWriter._parse_abend(rows) == "U4038"


def test_parse_outcome_abend_supersedes_rc_zero():
    """If both RC=0 and an abend appear, the parser must return the abend
    AND a synthetic high RC so callers cannot mis-read it as success.
    """
    rows = [
        " //STEP1   EXEC PGM=IEBGENER  RC=0000",
        " IEF142I STEP1 ABEND S0C7",
    ]
    rc, abend = JclWriter._parse_outcome(rows)
    assert abend == "S0C7"
    assert rc == ABEND_SYNTHETIC_RC
    assert rc != 0


def test_parse_outcome_no_abend_returns_numeric_rc():
    rows = [" COND CODE 0008"]
    rc, abend = JclWriter._parse_outcome(rows)
    assert rc == 8
    assert abend is None


def test_parse_outcome_clean_success():
    rows = [" COND CODE 0000"]
    rc, abend = JclWriter._parse_outcome(rows)
    assert rc == 0
    assert abend is None


def test_abend_pattern_rejects_random_words():
    """Word-boundary anchors keep us from matching 'S0C7' inside 'XS0C7X' etc."""
    rows = [" RANDOM NOISES0C7XYZ"]
    assert JclWriter._parse_abend(rows) is None


# ── Bug #1: DLM selection ──────────────────────────────────────────────────


def test_select_dlm_default_is_double_dollar():
    assert select_dlm("//STEP1 EXEC PGM=IEFBR14\n") == "$$"
    assert DLM_CANDIDATES[0] == "$$"


def test_select_dlm_falls_through_to_double_hash():
    content = "echo $$\nrm temp.$$\n"  # contains $$
    assert select_dlm(content) == "##"


def test_select_dlm_falls_through_to_double_at():
    content = "$$ everywhere ##\n"
    assert select_dlm(content) == "@@"


def test_select_dlm_falls_through_to_double_plus():
    content = "$$ ## @@\n"
    assert select_dlm(content) == "++"


def test_select_dlm_raises_when_all_collide():
    content = "$$ ## @@ ++ all here\n"
    with pytest.raises(ContentNotEncodable, match="all candidate"):
        select_dlm(content)


def test_iebgener_jcl_uses_selected_dlm():
    """JCL body must use the same delimiter at both open and close."""
    content = "first $$\nsecond ##\nlast line\n"
    jcl = build_iebgener_jcl("W00ABCDE", "ADCDB.X", "M", content)
    # Content contains $$ and ## → should pick @@
    assert "DLM=@@" in jcl
    # Close-marker line is a bare @@.
    assert "\n@@\n" in jcl
    # No DLM=$$ or DLM=## should be present.
    assert "DLM=$$" not in jcl
    assert "DLM=##" not in jcl


# ── Bug #4: JclSubmitError carries abend_code ─────────────────────────────


def test_jcl_submit_error_carries_abend_code():
    from mainframe_mcp.core.jcl_writer import JclSubmitError

    err = JclSubmitError("oops", abend_code="S0C7", rc=4095)
    assert err.abend_code == "S0C7"
    assert err.rc == 4095


def test_jcl_submit_error_no_abend_by_default():
    from mainframe_mcp.core.jcl_writer import JclSubmitError

    err = JclSubmitError("plain rc fail", rc=8)
    assert err.abend_code is None
    assert err.rc == 8
