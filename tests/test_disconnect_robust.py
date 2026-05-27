"""Unit tests for the robust disconnect / logoff state machine.

The session's disconnect() must produce a clean RACF release in the common
cases:

  * already at TSO READY
  * inside ISPF (PF3 unwinds to READY)
  * stuck on the =X log-disposition panel (set Process Option = 2)

…and degrade gracefully when none of those work, marking the result as
"dirty" so the audit log captures the abnormal exit.

These tests drive MainframeSession with a fake p3270 client that returns
canned screen content per call. No mainframe is touched.
"""
from __future__ import annotations

from itertools import cycle
from typing import Iterable
from unittest.mock import MagicMock

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core.session import MainframeSession


def _make_session(screens: Iterable[str]) -> tuple[MainframeSession, MagicMock]:
    """Build a session whose getScreen() walks ``screens`` in order, then sticks
    at the last entry. isConnected() returns True. Userid pre-set so the logoff
    branch fires.
    """
    sess = MainframeSession(Config())
    client = MagicMock()
    screens = list(screens)
    if not screens:
        screens = [""]
    # cycle the last element forever once exhausted
    feed = iter(screens + [screens[-1]] * 64)
    client.getScreen.side_effect = lambda: next(feed)
    client.isConnected.return_value = True
    client.waitForField.return_value = None
    client.disconnect.return_value = None
    client.endSession.return_value = None
    sess._client = client
    sess._userid = "ADCDA"
    return sess, client


# ── helpers ────────────────────────────────────────────────────────────────


def test_at_logon_banner_recognises_logon_arrow():
    assert MainframeSession._at_logon_banner("xx LOGON ===> yy") is True


def test_at_logon_banner_recognises_ikj56400a():
    assert MainframeSession._at_logon_banner(" IKJ56400A ENTER LOGON OR LOGOFF") is True


def test_at_logon_banner_recognises_tk5_welcome():
    screen = "The MVS 3.8j Turnkey system\nLogon ===> "
    assert MainframeSession._at_logon_banner(screen.upper()) is True


def test_at_logon_banner_rejects_unrelated():
    assert MainframeSession._at_logon_banner("ISPF primary option menu") is False


def test_at_logon_banner_recognises_adcd_welcome_logon_instruction():
    """ADCD VTAM post-LOGOFF screen shows 'Enter "LOGON" followed by ...'."""
    screen = '===> Enter "LOGON" followed by the TSO userid.'
    assert MainframeSession._at_logon_banner(screen.upper()) is True


def test_at_logon_banner_recognises_adcd_application_developer_banner():
    screen = "Application Developer System\n===> Enter LOGON ..."
    assert MainframeSession._at_logon_banner(screen.upper()) is True


def test_at_logon_banner_recognises_ikj56450i_logoff_complete():
    screen = " IKJ56450I LOGOFF SUCCESSFUL"
    assert MainframeSession._at_logon_banner(screen) is True


def test_scrub_clears_reenter_prompt():
    """Pre-flight scrub should send PA1 when REENTER prompt is on screen."""
    from unittest.mock import MagicMock
    from mainframe_mcp.config import Config

    sess = MainframeSession(Config())
    client = MagicMock()
    screens = iter([
        " IKJ56718A REENTER THIS OPERAND+ -\n",
        " READY\n",
        " READY\n",
        " READY\n",
    ])
    client.getScreen.side_effect = lambda: next(screens)
    sess._client = client
    sess._scrub_stale_prompts()
    client.sendPA.assert_called_with(1)


def test_scrub_clears_sysout_class_prompt():
    from unittest.mock import MagicMock
    from mainframe_mcp.config import Config

    sess = MainframeSession(Config())
    client = MagicMock()
    screens = iter([
        " IKJ56700A ENTER A SYSTEM OUTPUT CLASS -\n",
        " READY\n",
        " READY\n",
    ])
    client.getScreen.side_effect = lambda: next(screens)
    sess._client = client
    sess._scrub_stale_prompts()
    client.sendPA.assert_called_with(1)


def test_scrub_noop_on_clean_session():
    from unittest.mock import MagicMock
    from mainframe_mcp.config import Config

    sess = MainframeSession(Config())
    client = MagicMock()
    client.getScreen.return_value = " READY\n"
    sess._client = client
    sess._scrub_stale_prompts()
    client.sendPA.assert_not_called()
    client.clearScreen.assert_not_called()


def test_scrub_clears_hercules_banner_with_clear():
    from unittest.mock import MagicMock
    from mainframe_mcp.config import Config

    sess = MainframeSession(Config())
    client = MagicMock()
    screens = iter([
        " Hercules Version : 4.9\n",
        " Logon ===>\n",
        " Logon ===>\n",
    ])
    client.getScreen.side_effect = lambda: next(screens)
    sess._client = client
    sess._scrub_stale_prompts()
    client.clearScreen.assert_called()


def test_dispose_field_col_arrow_marker():
    line = "  Process Option . . . . L  1. Print"
    after = line.index("Process Option") + len("Process Option")
    col = MainframeSession._dispose_field_col(line, after)
    # Cursor lands where 'L' sits.
    assert line[col - 1] == "L"


def test_dispose_field_col_handles_arrow_style():
    line = "  Process Option ===> 2  "
    after = line.index("Process Option") + len("Process Option")
    col = MainframeSession._dispose_field_col(line, after)
    assert line[col - 1] == "2"


# ── disconnect: happy path: already at READY ────────────────────────────────


def test_disconnect_clean_when_already_at_ready(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _x: None)
    ready_screen = "                                                                                \nREADY\n"
    banner_after_logoff = " IKJ56400A ENTER LOGON OR LOGOFF\n"
    sess, client = _make_session([ready_screen, ready_screen, banner_after_logoff])
    out = sess.disconnect()
    assert out == "disconnected (clean)"
    # LOGOFF was sent.
    assert any(
        call.args == ("LOGOFF",) for call in client.sendText.call_args_list
    )
    # No PF3 needed since we were already at READY.
    assert client.sendPF.call_count == 0


# ── disconnect: inside ISPF — PF3 unwinds to READY ─────────────────────────


def test_disconnect_pf3_unwinds_ispf_to_ready(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _x: None)
    ispf_primary = " ISPF Primary Option Menu\n"
    ready_screen = "READY\n"
    banner = " Logon ===> \n"
    # Sequence: keep returning ISPF a few times so PF3 fires, then READY,
    # then banner after LOGOFF.
    feed = [ispf_primary] * 3 + [ready_screen, ready_screen, banner]
    sess, client = _make_session(feed)
    out = sess.disconnect()
    assert out == "disconnected (clean)"
    # At least one PF3 fired during the unwind.
    assert client.sendPF.call_count >= 1
    # LOGOFF eventually issued.
    assert any(c.args == ("LOGOFF",) for c in client.sendText.call_args_list)


# ── disconnect: log-disposition panel handled ──────────────────────────────


def test_disconnect_handles_log_disposition_panel(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _x: None)
    log_disposition = (
        "  Specify Disposition of Log Data Set         Invalid value\n"
        "  Process Option . . . . L  1. Print data set and delete\n"
    )
    ready_screen = "READY\n"
    banner = " IKJ56400A ENTER LOGON OR LOGOFF\n"
    feed = [log_disposition, log_disposition, ready_screen, ready_screen, banner]
    sess, client = _make_session(feed)
    out = sess.disconnect()
    assert out == "disconnected (clean)"
    # The "2" was typed into the Process Option field at least once.
    text_calls = [c.args[0] for c in client.sendText.call_args_list]
    assert "2" in text_calls
    assert "LOGOFF" in text_calls


# ── disconnect: dirty fallback when READY never reached ───────────────────


def test_disconnect_dirty_when_ready_never_reached(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _x: None)
    stuck_screen = "  some unrecoverable panel without READY  \n"
    sess, client = _make_session([stuck_screen])
    out = sess.disconnect()
    assert out == "disconnected (dirty)"
    # Fallback typed LOGOFF blindly.
    assert any(c.args == ("LOGOFF",) for c in client.sendText.call_args_list)
    # Subprocess still got torn down.
    client.disconnect.assert_called_once()
    client.endSession.assert_called_once()


# ── disconnect: dirty when banner never confirms ─────────────────────────


def test_disconnect_dirty_when_banner_never_returns(monkeypatch):
    """READY reached, LOGOFF issued, but the logon banner never re-displays.
    Should mark dirty so the audit log captures the abnormal exit.
    """
    monkeypatch.setattr("time.sleep", lambda _x: None)
    ready_screen = "READY\n"
    weird_screen = "neither READY nor a logon banner\n"
    feed = [ready_screen] + [weird_screen] * 32
    sess, client = _make_session(feed)
    out = sess.disconnect()
    assert out == "disconnected (dirty)"


# ── disconnect: not connected short-circuit ────────────────────────────────


def test_disconnect_when_not_connected():
    sess = MainframeSession(Config())
    assert sess._client is None
    out = sess.disconnect()
    assert out == "not connected"
