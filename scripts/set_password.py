"""One-off helper: stores a RACF password in the OS keychain.

Usage:
    python scripts/set_password.py <userid>

Prompts for the password (hidden), stores it under service 'mainframe-mcp'.
"""
from __future__ import annotations

import getpass
import sys

import keyring

SERVICE = "mainframe-mcp"


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: python scripts/set_password.py <userid>", file=sys.stderr)
        return 2
    userid = sys.argv[1]
    pw = getpass.getpass(f"Password for {userid}: ")
    if not pw:
        print("empty password rejected", file=sys.stderr)
        return 1
    keyring.set_password(SERVICE, userid, pw)
    print(f"stored password for {userid} in keyring service '{SERVICE}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
