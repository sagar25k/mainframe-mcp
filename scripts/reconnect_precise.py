"""Reconnect dangling ADCDC session by positioning cursor precisely on
the Reconnect mark column (instead of relying on tab counts which are
fragile on the TSO/E LOGON panel).
"""
from __future__ import annotations

import time

import keyring

from mainframe_mcp.config import load_config
from mainframe_mcp.core.session import KEYRING_SERVICE, MainframeSession


def main() -> int:
    cfg = load_config()
    sess = MainframeSession(cfg)
    sess.connect()
    client = sess._client
    assert client is not None

    pw = keyring.get_password(KEYRING_SERVICE, "ADCDC")
    if not pw:
        print("no keyring password")
        return 2

    # Drive to TSO/E LOGON panel.
    sess._drive_to_tso_logon_panel("ADCDC")
    print("--- TSO/E LOGON panel ---")
    print((client.getScreen() or "")[:1200])

    # The panel layout on ADCD:
    #   Row 7  col 18  Password ===>
    #   Row 21 ...      -Nomail   -Nonotice   -Reconnect   -OIDcard
    # The Reconnect mark field is at row 21 col 45 (1-indexed).
    # p3270 moveTo uses 1-based row and col.

    # Type password at password field (cursor is already there after
    # the LOGON command finished).
    client.sendText(pw)

    # Move directly to the Reconnect mark and stamp S.
    client.moveTo(21, 45)
    client.sendText("S")
    print("--- after positioning S at row 21 col 45 ---")
    print((client.getScreen() or "")[15*80:22*80])

    client.sendEnter()
    time.sleep(2.5)
    try:
        client.waitForField()
    except Exception:
        pass
    print("--- after ENTER ---")
    print(client.getScreen() or "")

    # Push past banner / proc messages.
    for i in range(10):
        client.sendEnter()
        time.sleep(0.8)
        try:
            client.waitForField()
        except Exception:
            pass
        scr = client.getScreen() or ""
        upper = scr.upper()
        if any(line.strip() == "READY" for line in upper.splitlines()):
            print(f"--- READY after ENTER #{i+1} ---")
            print(scr[:600])
            break
        if "F3=EXIT" in upper or "PRIMARY OPTION" in upper:
            print(f"--- INSIDE ISPF after ENTER #{i+1} ---")
            print(scr[:600])
            break
    else:
        print("--- never reached READY/ISPF ---")
        print((client.getScreen() or "")[:1500])
        sess.disconnect()
        return 3

    # LOGOFF cleanly.
    upper = (client.getScreen() or "").upper()
    if "F3=EXIT" in upper or "PRIMARY OPTION" in upper:
        client.sendText("=X")
        client.sendEnter()
        time.sleep(1.5)
        try:
            client.waitForField()
        except Exception:
            pass
    client.sendText("LOGOFF")
    client.sendEnter()
    time.sleep(3.0)
    try:
        client.waitForField()
    except Exception:
        pass
    print("--- post-LOGOFF screen ---")
    print((client.getScreen() or "")[:600])
    sess.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
