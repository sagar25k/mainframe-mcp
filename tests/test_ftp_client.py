from __future__ import annotations

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core.ftp_client import MainframeFTP


@pytest.fixture
def client():
    return MainframeFTP(Config())


def test_quote_dsn_uppercases_and_quotes(client):
    assert client._quote_dsn("adcdc.source.cobol") == "'ADCDC.SOURCE.COBOL'"


def test_quote_dsn_strips_existing_quotes(client):
    assert client._quote_dsn("'adcdc.test'") == "'ADCDC.TEST'"


def test_quote_dsn_preserves_member_syntax(client):
    assert client._quote_dsn("adcdc.src(pay001)") == "'ADCDC.SRC(PAY001)'"


def test_parse_info_lines_extracts_dcb(client):
    lines = [
        "Volume Unit    Referred Ext Used Recfm Lrecl BlkSz Dsorg Dsname",
        "USR001 3390   2026/01/01  1   12   FB     80   8000   PS    ADCDC.TEST",
    ]
    info = client._parse_info_lines("ADCDC.TEST", lines)
    assert info.volume == "USR001"
    assert info.recfm == "FB"
    assert info.lrecl == "80"
    assert info.blksize == "8000"
    assert info.dsorg == "PS"


def test_parse_info_lines_returns_blank_when_header_missing(client):
    info = client._parse_info_lines("X", ["random noise"])
    assert info.volume == ""
    assert info.recfm == ""


def test_is_not_found_detects_550_marker(client):
    from ftplib import error_perm

    err = error_perm("550 NO DATA SETS FOUND")
    assert client._is_not_found(err) is True


def test_is_not_found_false_for_other_errors(client):
    from ftplib import error_perm

    assert client._is_not_found(error_perm("530 Not logged in")) is False
