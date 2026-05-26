from __future__ import annotations

import pytest

from mainframe_mcp.config import Config, ScopeCfg
from mainframe_mcp.core.exceptions import PermissionDenied
from mainframe_mcp.safety.permissions import check_write_allowed, is_suggest_only


def _cfg(**scope_kwargs) -> Config:
    cfg = Config()
    cfg.scope = ScopeCfg(**scope_kwargs)
    return cfg


def test_allows_when_pattern_matches():
    cfg = _cfg(allowed_datasets=["ADCDB.*"])
    check_write_allowed("ADCDB.SOURCE.COBOL", cfg)


def test_refuses_when_not_in_allow_list():
    cfg = _cfg(allowed_datasets=["ADCDB.*"])
    with pytest.raises(PermissionDenied, match="not match"):
        check_write_allowed("OTHER.STUFF", cfg)


def test_refuses_empty_allow_list():
    cfg = _cfg(allowed_datasets=[])
    with pytest.raises(PermissionDenied, match="empty"):
        check_write_allowed("ANY.DS", cfg)


def test_forbidden_pattern_overrides_allow():
    cfg = _cfg(
        allowed_datasets=["SYS1.*"],
        forbidden_patterns=["SYS1.*"],
    )
    with pytest.raises(PermissionDenied, match="forbidden"):
        check_write_allowed("SYS1.PARMLIB", cfg)


def test_read_only_pattern_blocks_writes():
    cfg = _cfg(
        allowed_datasets=["*.PROD.*"],
        read_only_patterns=["*.PROD.*"],
    )
    with pytest.raises(PermissionDenied, match="read-only"):
        check_write_allowed("FOO.PROD.JCL", cfg)


def test_dataset_name_required():
    cfg = _cfg(allowed_datasets=["ADCDB.*"])
    with pytest.raises(PermissionDenied, match="required"):
        check_write_allowed("", cfg)


def test_strips_quotes_and_uppercases():
    cfg = _cfg(allowed_datasets=["ADCDB.*"])
    check_write_allowed("'adcdb.source.cobol'", cfg)


def test_is_suggest_only_matches_pattern():
    cfg = _cfg(suggest_only_patterns=["*.SECURITY.*"])
    assert is_suggest_only("PROD.SECURITY.EXITS", cfg) is True
    assert is_suggest_only("ADCDB.SOURCE.COBOL", cfg) is False


def test_glob_star_matches_multiple_qualifiers():
    cfg = _cfg(allowed_datasets=["ADCDB.*"])
    # Bare ADCDB matches if pattern explicit; ADCDB.X.Y.Z matches `ADCDB.*`
    # because fnmatch '*' eats dots too.
    check_write_allowed("ADCDB.X.Y.Z", cfg)
