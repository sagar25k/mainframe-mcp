"""One-shot diagnostic: step through the login drive loop on TK5 and
print the marker state per iteration so we can see which state actually
appears after fresh connect. Read-only — only sends LOGON / CLEAR.
"""
from __future__ import annotations

import time

from mainframe_mcp.core.screen_parser import format_screen
from mainframe_mcp.runtime import get_runtime


def main() -> None:
    rt = get_runtime()
    rt.session.connect()
    client = rt.session._client
    for i in range(8):
        try:
            client.waitForField()
        except Exception:
            pass
        s = client.getScreen() or ""
        upper = s.upper()
        markers = {
            "LOGON_ARROW": "LOGON ===>" in upper,
            "HERCULES": "HERCULES VERSION" in upper,
            "INPUT_NOT_REC": "INPUT NOT RECOGNIZED" in upper,
            "IKJ56400A": "IKJ56400A" in upper,
            "IKJ56425I": "IKJ56425I" in upper,
            "PWD_PROMPT": rt.session._at_password_prompt(upper),
        }
        print(f"=== iter {i} {markers} ===")
        print(format_screen(s)[:600])
        print()

        if markers["PWD_PROMPT"]:
            print("REACHED PASSWORD PROMPT")
            break
        if markers["HERCULES"] or markers["INPUT_NOT_REC"]:
            print("ACTION: CLEAR")
            client.clearScreen()
        elif markers["LOGON_ARROW"]:
            print("ACTION: LOGON HERC01")
            client.sendText("LOGON HERC01")
            client.sendEnter()
        elif markers["IKJ56400A"] or markers["IKJ56425I"]:
            print("ACTION: LOGON HERC01 (recovery)")
            client.sendText("LOGON HERC01")
            client.sendEnter()
        elif i == 0:
            print("ACTION: blind LOGON HERC01")
            client.sendText("LOGON HERC01")
            client.sendEnter()
        else:
            print("ACTION: wait")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
