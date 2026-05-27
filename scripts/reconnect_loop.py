"""Iteratively claim and LOGOFF each dangling ADCDC TSO session.

Each loop: Reconnect → wait for state → LOGOFF cleanly → disconnect.
Repeat until LOGON ADCDC succeeds without IKJ56425I. Caps at 8 cycles.
"""
from __future__ import annotations

import time

import keyring

from mainframe_mcp.config import load_config
from mainframe_mcp.core.session import KEYRING_SERVICE, MainframeSession


MAX_CYCLES = 8


def one_cycle(cycle: int, pw: str) -> str:
    """Returns one of: 'reconnected_and_logged_off', 'fresh_login_ok',
    'still_dangling', 'fatal'."""
    sess = MainframeSession(load_config())
    sess.connect()
    client = sess._client
    assert client is not None

    # Step 1: drive to TSO/E LOGON panel.
    sess._drive_to_tso_logon_panel("ADCDC")
    scr = client.getScreen() or ""
    if "TSO/E LOGON" not in scr.upper():
        sess.disconnect()
        return "fatal"

    # Step 2: position on Password field, type password.
    # Password field is at row 7 col 18 on ADCD's panel.
    client.moveTo(7, 19)
    client.sendText(pw)

    # Step 3: position on Reconnect mark and stamp S.
    # Reconnect mark is at row 21 col 46 on ADCD's panel.
    client.moveTo(21, 46)
    client.sendText("S")

    client.sendEnter()
    time.sleep(2.5)
    try:
        client.waitForField()
    except Exception:
        pass
    scr = client.getScreen() or ""
    upper = scr.upper()

    if "IKJ56425I" in upper:
        # The Reconnect mark didn't take, OR another dangling exists.
        # Send LOGOFF at the IKJ56400A recovery prompt to at least end
        # this LOGON attempt cleanly.
        if "IKJ56400A" in upper:
            client.sendText("LOGOFF")
            client.sendEnter()
            time.sleep(2.0)
        sess.disconnect()
        return "still_dangling"

    # Push past banner / proc messages → READY or ISPF.
    landed = False
    for _ in range(15):
        try:
            client.waitForField()
        except Exception:
            pass
        upper = (client.getScreen() or "").upper()
        if any(line.strip() == "READY" for line in upper.splitlines()):
            landed = True
            break
        if "F3=EXIT" in upper or "PRIMARY OPTION" in upper:
            landed = True
            break
        client.sendEnter()
        time.sleep(0.6)

    if not landed:
        sess.disconnect()
        return "still_dangling"

    # We're in. LOGOFF cleanly.
    upper = (client.getScreen() or "").upper()
    if "F3=EXIT" in upper or "PRIMARY OPTION" in upper:
        # Bail out of ISPF first.
        client.sendText("=X")
        client.sendEnter()
        time.sleep(1.0)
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
    sess.disconnect()
    return "reconnected_and_logged_off"


def main() -> int:
    pw = keyring.get_password(KEYRING_SERVICE, "ADCDC")
    if not pw:
        print("no keyring password for ADCDC")
        return 2

    for cycle in range(1, MAX_CYCLES + 1):
        print(f"\n=== Cycle {cycle} ===")
        result = one_cycle(cycle, pw)
        print(f"  result: {result}")
        if result == "fresh_login_ok":
            return 0
        if result == "fatal":
            return 3
        # Test fresh login by reusing one_cycle without Reconnect.
        # Easier: just try fresh login via session_tools.
        from mainframe_mcp.tools import session_tools
        # Reset runtime so a fresh session is made.
        import mainframe_mcp.runtime as runtime_mod
        runtime_mod._runtime = None
        try:
            connect_out = session_tools.connect()
            print(f"  fresh connect: {connect_out[:120]}")
            login_out = session_tools.login("ADCDC")
            print(f"  fresh login : {login_out[:120]}")
            if login_out.startswith("ERROR") and "READY" in login_out:
                pass  # shouldn't happen
            if not login_out.startswith("ERROR"):
                # Success — clean up by issuing LOGOFF + disconnect.
                print("  fresh LOGON succeeded — dangling sessions cleared.")
                session_tools.disconnect()
                return 0
        except Exception as e:
            print(f"  fresh login raised: {e}")
        finally:
            try:
                session_tools.disconnect()
            except Exception:
                pass
            runtime_mod._runtime = None

    print("\nExhausted cycles without clean login.")
    return 4


if __name__ == "__main__":
    raise SystemExit(main())
