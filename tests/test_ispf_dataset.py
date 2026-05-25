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


# ── tests for the 3.4 → M → B read_member flow ─────────────────────────────


def test_is_browse_chrome_filters_title_command_dividers():
    chrome_examples = [
        "  BROWSE    ADCDC.TEST(MEM) - 01.00     Line 00000000 Col 001 080",
        " Command ===>                            Scroll ===> CSR",
        " ********************************* Top of Data ************************",
        " ****************************** Bottom of Data ************************",
        "",
        " ----+----1----+----2----+----3----+----4----+----5",
        "  Menu  Utilities  Compilers  Options  Help",
        " F1=Help      F3=Exit",
    ]
    for line in chrome_examples:
        assert IspfDatasetAdapter._is_browse_chrome(line), f"should be chrome: {line!r}"


def test_is_browse_chrome_passes_data():
    data_examples = [
        " //ISPFPROC JOB MSGCLASS=H",
        " //         EXEC PGM=IEFBR14",
        "       IF X = 1 THEN",
        "         PERFORM 1000-INIT",
    ]
    for line in data_examples:
        assert not IspfDatasetAdapter._is_browse_chrome(line), f"should be data: {line!r}"


def test_extract_browse_data_lines_keeps_only_data():
    rows = [
        "  BROWSE    ADCDC.TEST(M) - 01.00  Line 00000000 Col 001 080",
        " Command ===>                       Scroll ===> CSR",
        " ********************************* Top of Data **********************",
        " //ISPFPROC JOB MSGCLASS=H",
        " //         EXEC PGM=IEFBR14",
        " ****************************** Bottom of Data **********************",
    ]
    out: list[str] = []
    IspfDatasetAdapter._extract_browse_data_lines(rows, out)
    assert out == [
        " //ISPFPROC JOB MSGCLASS=H",
        " //         EXEC PGM=IEFBR14",
    ]


def test_at_browse_bottom_detects_marker():
    assert IspfDatasetAdapter._at_browse_bottom([" Bottom of Data "]) is True
    assert IspfDatasetAdapter._at_browse_bottom([" END OF DATA "]) is True
    assert IspfDatasetAdapter._at_browse_bottom([" Top of Data"]) is False
    assert IspfDatasetAdapter._at_browse_bottom([" //JOB DATA"]) is False


def test_find_row_with_exact_dataset():
    rows = [
        "DSLIST - Data Sets Matching ADCDC.*",
        "Command ===>",
        "   Command - Enter / to select action",
        "   ADCDC.NEWFILE",
        "   ADCDC.SOURCE.COBOL",
        "   OTHER.PROJ",
    ]
    assert IspfDatasetAdapter._find_row_with(rows, "ADCDC.SOURCE.COBOL", exact_dataset=True) == 5
    assert IspfDatasetAdapter._find_row_with(rows, "ADCDC.NEWFILE", exact_dataset=True) == 4
    assert IspfDatasetAdapter._find_row_with(rows, "MISSING.DS", exact_dataset=True) is None


def test_find_row_with_exact_member():
    rows = [
        " Menu  Functions  Confirm",
        "  MEMBER   VV.MM  CREATED",
        "   PAY001  01.00  2026/01/01",
        "   TAX002  01.00  2026/01/01",
    ]
    assert IspfDatasetAdapter._find_row_with(rows, "PAY001", exact_member=True) == 3
    assert IspfDatasetAdapter._find_row_with(rows, "TAX002", exact_member=True) == 4
    assert IspfDatasetAdapter._find_row_with(rows, "NOPE", exact_member=True) is None


def test_find_row_with_member_underscore_field():
    """ISPF DSLIST member panel renders line-command field as underscores."""
    rows = [
        "DSLIST            ADCD.Z110S.PROCLIB                     Row 00001 of 00101",
        "           Name     Prompt       Size   Created          Changed          ID",
        "  _________ ARCHJCL                  69  2009/05/11  2009/05/11 22:37  IBMUSER",
        "  _________ CAJCL                    76  2009/05/11  2009/05/11 22:37  IBMUSER",
    ]
    assert IspfDatasetAdapter._find_row_with(rows, "ARCHJCL", exact_member=True) == 3
    assert IspfDatasetAdapter._find_row_with(rows, "CAJCL", exact_member=True) == 4
    assert IspfDatasetAdapter._find_row_with(rows, "MISSING", exact_member=True) is None


def test_screen_says_empty_member_list():
    assert IspfDatasetAdapter._screen_says_empty_member_list([" NO MEMBERS in PDS "]) is True
    assert IspfDatasetAdapter._screen_says_empty_member_list([" EMPTY DATA SET"]) is True
    assert IspfDatasetAdapter._screen_says_empty_member_list([" 5 members listed"]) is False
