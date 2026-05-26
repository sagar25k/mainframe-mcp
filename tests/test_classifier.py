from __future__ import annotations

from mainframe_mcp.config import Config, ScopeCfg
from mainframe_mcp.safety.classifier import Tier, classify_change


def _cfg(**scope_kwargs) -> Config:
    cfg = Config()
    cfg.scope = ScopeCfg(**scope_kwargs)
    return cfg


def test_suggest_only_pattern_short_circuits():
    cfg = _cfg(suggest_only_patterns=["*.SECURITY.*"])
    assert classify_change("PROD.SECURITY.EXITS(X)", "logic", "", cfg=cfg) is Tier.SUGGEST


def test_delete_is_always_confirm():
    cfg = _cfg()
    assert classify_change("ADCDB.JCL(X)", "delete", "", cfg=cfg) is Tier.CONFIRM


def test_create_is_always_confirm():
    cfg = _cfg()
    assert classify_change("ADCDB.JCL(X)", "create", "", cfg=cfg) is Tier.CONFIRM


def test_whitespace_only_is_auto():
    cfg = _cfg()
    diff = (
        "--- a/x\n"
        "+++ b/x\n"
        "@@ -1,2 +1,2 @@\n"
        "-foo bar\n"
        "+foo   bar\n"
    )
    assert classify_change("ADCDB.JCL(X)", "logic", diff, cfg=cfg) is Tier.AUTO


def test_comment_only_is_auto_jcl():
    cfg = _cfg()
    diff = (
        "--- a/x\n"
        "+++ b/x\n"
        "@@ -1,1 +1,2 @@\n"
        " //STEP1 EXEC PGM=IEFBR14\n"
        "+//* added comment line\n"
    )
    assert classify_change("ADCDB.JCL(X)", "logic", diff, cfg=cfg) is Tier.AUTO


def test_logic_change_is_confirm():
    cfg = _cfg()
    diff = (
        "--- a/x\n"
        "+++ b/x\n"
        "@@ -1,1 +1,1 @@\n"
        "-    MOVE 1 TO X\n"
        "+    MOVE 2 TO X\n"
    )
    assert classify_change("ADCDB.COBOL(X)", "logic", diff, cfg=cfg) is Tier.CONFIRM


def test_format_change_type_is_auto():
    cfg = _cfg()
    assert classify_change("ADCDB.JCL(X)", "format", "", cfg=cfg) is Tier.AUTO


def test_jcl_pgm_change_is_confirm_not_auto():
    cfg = _cfg()
    diff = (
        "--- a/x\n"
        "+++ b/x\n"
        "@@ -1,1 +1,1 @@\n"
        "-//STEP1 EXEC PGM=IEFBR14\n"
        "+//STEP1 EXEC PGM=PAYROLL\n"
    )
    assert classify_change("ADCDB.JCL(X)", "logic", diff, cfg=cfg) is Tier.CONFIRM
