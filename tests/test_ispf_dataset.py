from __future__ import annotations

import pytest

from mainframe_mcp.core.ispf_dataset import IspfDatasetAdapter


def test_extract_dataset_names_listc_filters_by_prefix():
    rows = [
        " LISTC LEVEL(ADCDC)",
        " NONVSAM ------- ADCDC.TEST",
        " NONVSAM ------- ADCDC.SOURCE.COBOL",
        " NONVSAM ------- OTHER.IGNORE.ME",
        " READY",
    ]
    names = IspfDatasetAdapter._extract_dataset_names_listc(rows, prefix="ADCDC")
    assert names == ["ADCDC.TEST", "ADCDC.SOURCE.COBOL"]


def test_extract_dataset_names_listc_dedupes():
    rows = [
        " NONVSAM ------- ADCDC.TEST",
        " NONVSAM ------- ADCDC.TEST",
        " NONVSAM ------- ADCDC.OTHER",
    ]
    names = IspfDatasetAdapter._extract_dataset_names_listc(rows, prefix="ADCDC")
    assert names == ["ADCDC.TEST", "ADCDC.OTHER"]


def test_extract_member_names_from_listds_output():
    rows = [
        " LISTDS 'ADCD.Z110S.PROCLIB' MEMBERS",
        " ADCD.Z110S.PROCLIB",
        " --RECFM-LRECL-BLKSIZE-DSORG",
        "   FB    80    27920   PO",
        " --VOLUMES--",
        "   VPMVSA",
        " --MEMBERS--",
        "   ISPFPROC   ISPFLITE   IKJACCNT",
        "   TSO        DBSPROC    DBSDIAG",
        " READY",
    ]
    members = IspfDatasetAdapter._extract_member_names(rows)
    assert members == ["ISPFPROC", "ISPFLITE", "IKJACCNT", "TSO", "DBSPROC", "DBSDIAG"]


def test_parse_listds_dcb():
    rows = [
        " LISTDS 'ADCD.Z110S.PROCLIB'",
        " ADCD.Z110S.PROCLIB",
        " --RECFM-LRECL-BLKSIZE-DSORG",
        "   FB    80    27920   PO",
        " --VOLUMES--",
        "   VPMVSA",
        " READY",
    ]
    info = IspfDatasetAdapter._parse_listds("ADCD.Z110S.PROCLIB", rows)
    assert info.recfm == "FB"
    assert info.lrecl == "80"
    assert info.blksize == "27920"
    assert info.dsorg == "PO"
    assert info.volume == "VPMVSA"


def test_extract_printds_body_strips_chrome():
    rows = [
        " READY",
        " PRINTDS DSNAME('ADCD.Z110S.PROCLIB(ISPFPROC)') NOHEAD",
        "  //ISPFPROC JOB ",
        "  //         EXEC PGM=IEFBR14",
        " ***",
        "  //SYSPRINT DD SYSOUT=*",
        " READY",
    ]
    body = IspfDatasetAdapter._extract_printds_body(rows)
    assert "//ISPFPROC JOB" in body
    assert "//SYSPRINT DD" in body
    assert "READY" not in body
    assert "PRINTDS" not in body


def test_mentions_not_found_true():
    rows = [" DATA SET NOT FOUND", " READY"]
    assert IspfDatasetAdapter._mentions_not_found(rows) is True


def test_mentions_not_found_false():
    assert IspfDatasetAdapter._mentions_not_found(["some text"]) is False


def test_split_pds_member_valid():
    pds, m = IspfDatasetAdapter._split_pds_member("ADCD.Z110S.PROCLIB(ISPFPROC)")
    assert pds == "ADCD.Z110S.PROCLIB"
    assert m == "ISPFPROC"


def test_split_pds_member_invalid_raises():
    with pytest.raises(ValueError):
        IspfDatasetAdapter._split_pds_member("not a member spec")


def test_has_more_prompt_true():
    assert IspfDatasetAdapter._has_more_prompt([" foo", "  ***"]) is True


def test_has_more_prompt_false():
    assert IspfDatasetAdapter._has_more_prompt([" foo", " bar"]) is False
