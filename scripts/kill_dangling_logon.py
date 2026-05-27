"""Kill a dangling ADCDC TSO session by issuing LOGOFF at the
IKJ56400A recovery prompt. Use when login fails with
'IKJ56425I LOGON rejected, UserId ADCDC already logged on'.
"""
from __future__ import annotations

import time

from mainframe_mcp.config import load_config
from mainframe_mcp.core.session import MainframeSession


def main() -> int:
    sess = MainframeSession(load_config())
    sess.connect()
    client = sess._client
    assert client is not None

    # Step 1: provoke the IKJ56400A prompt by attempting LOGON.
    client.sendText("LOGON ADCDC")
    client.sendEnter()
    time.sleep(1.5)
    try:
        client.waitForField()
    except Exception:
        pass
    scr = (client.getScreen() or "").upper()

    # On the TSO/E LOGON panel itself we need to send PF3 (Logoff) or
    # park at the panel; the dangling-session message only appears
    # AFTER we submit the password. Send a dummy password to trigger
    # the IKJ56425I + IKJ56400A pair, then LOGOFF.
    if "TSO/E LOGON" in scr:
        # Just press ENTER with no password to trip an error and bounce
        # to a state where LOGOFF works. Actually PF3 (Logoff) from
        # this panel terminates the LOGON attempt cleanly.
        client.sendPF(3)
        client.sendEnter()
        time.sleep(1.0)
        try:
            client.waitForField()
        except Exception:
            pass
        scr = (client.getScreen() or "").upper()

    print("--- screen before LOGOFF ---")
    print(client.getScreen() or "")

    if "IKJ56400A" in scr or "ENTER LOGON OR LOGOFF" in scr:
        client.sendText("LOGOFF")
        client.sendEnter()
        time.sleep(3.0)
        try:
            client.waitForField()
        except Exception:
            pass
        print("--- screen after LOGOFF ---")
        print(client.getScreen() or "")

    sess.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
