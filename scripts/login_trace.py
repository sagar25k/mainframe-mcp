"""Login flow with deep trace — invokes the actual session.login()
path but with explicit screen dumps before/after each milestone, so
we can see exactly where the Reconnect attempt is failing.
"""
from __future__ import annotations

import logging
import time

import keyring

from mainframe_mcp.config import load_config
from mainframe_mcp.core.session import KEYRING_SERVICE, MainframeSession


def dump(label: str, screen: str) -> None:
    print(f"\n========== {label} ==========")
    print(screen)
    print("=" * 60)


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    cfg = load_config()
    sess = MainframeSession(cfg)
    sess.connect()
    client = sess._client
    assert client is not None

    pw = keyring.get_password(KEYRING_SERVICE, "ADCDC")
    if not pw:
        print("no keyring password for ADCDC")
        return 2

    dump("00 after connect", client.getScreen() or "")

    # Step A: drive to TSO/E LOGON panel via the session helper.
    sess._drive_to_tso_logon_panel("ADCDC")
    dump("01 after _drive_to_tso_logon_panel", client.getScreen() or "")

    # Step B: send password (no Reconnect) — expect IKJ56425I.
    client.sendText(pw)
    client.sendEnter()
    time.sleep(1.5)
    try:
        client.waitForField()
    except Exception:
        pass
    dump("02 after password (attempt 0, no Reconnect)", client.getScreen() or "")

    # Step C: drive back to LOGON panel for attempt 1.
    sess._drive_to_tso_logon_panel("ADCDC")
    dump("03 driven back to LOGON panel", client.getScreen() or "")

    # Step D: send password + Reconnect mark.
    client.sendText(pw)
    for _ in range(10):
        client.sendTab()
    client.sendText("S")
    client.sendEnter()
    time.sleep(2.0)
    try:
        client.waitForField()
    except Exception:
        pass
    dump("04 after password + Reconnect=S", client.getScreen() or "")

    # Step E: hit ENTER a few times to chase past PROC/ACCT messages.
    for i in range(6):
        client.sendEnter()
        time.sleep(0.8)
        try:
            client.waitForField()
        except Exception:
            pass
        dump(f"05+{i} ENTER", client.getScreen() or "")
        upper = (client.getScreen() or "").upper()
        if "READY" in upper or "F3=EXIT" in upper or "PRIMARY OPTION" in upper:
            print("REACHED READY/ISPF")
            break

    sess.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
