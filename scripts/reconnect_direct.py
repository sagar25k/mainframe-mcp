"""Use LOGON ADCDC RECONNECT command syntax to claim the dangling session.

Skips the TSO/E LOGON panel field-tab nonsense entirely. After this
runs, the dangling session is claimed and we can either keep it or
LOGOFF cleanly.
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

    # Send LOGON ADCDC RECONNECT at VTAM Application Selection prompt.
    client.sendText("LOGON ADCDC RECONNECT")
    client.sendEnter()
    time.sleep(2.0)
    try:
        client.waitForField()
    except Exception:
        pass
    scr = client.getScreen() or ""
    print("--- after LOGON ADCDC RECONNECT ---")
    print(scr[:1500])

    # Should land on TSO/E LOGON panel with Reconnect pre-marked, or
    # directly at password prompt. Type password.
    client.sendText(pw)
    client.sendEnter()
    time.sleep(2.0)
    try:
        client.waitForField()
    except Exception:
        pass
    scr = client.getScreen() or ""
    print("--- after password ---")
    print(scr[:1500])

    # Push through PROC / ACCT / banner.
    for i in range(8):
        client.sendEnter()
        time.sleep(0.8)
        try:
            client.waitForField()
        except Exception:
            pass
        scr = client.getScreen() or ""
        upper = scr.upper()
        if any(line.strip() == "READY" for line in upper.splitlines()) or \
           "F3=EXIT" in upper or "PRIMARY OPTION" in upper:
            print(f"--- REACHED READY/ISPF after ENTER #{i+1} ---")
            print(scr[:600])
            break
    else:
        print("--- never reached READY/ISPF ---")
        print(scr[:1500])

    # If we got in, log off cleanly so the next run starts fresh.
    # Send LOGOFF from TSO READY.
    print("--- attempting clean LOGOFF ---")
    upper = (client.getScreen() or "").upper()
    if "F3=EXIT" in upper or "PRIMARY OPTION" in upper:
        # Inside ISPF — split-screen out with =X
        client.sendText("=X")
        client.sendEnter()
        time.sleep(1.0)
        try:
            client.waitForField()
        except Exception:
            pass
    # Now should be at READY (or close); send LOGOFF.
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
