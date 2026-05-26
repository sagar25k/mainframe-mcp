"""Persistent TN3270 session wrapper around p3270.P3270Client."""
from __future__ import annotations

import logging
import threading
import time
from typing import Optional

import keyring

try:
    from p3270 import P3270Client
except Exception:  # pragma: no cover - import-time guard for environments without s3270
    P3270Client = None  # type: ignore[assignment]

from ..config import Config
from .exceptions import LoginError, ScreenTimeout, SessionError
from .screen_parser import format_screen, normalize_screen

logger = logging.getLogger("mainframe_mcp.session")

KEYRING_SERVICE = "mainframe-mcp"

VALID_AIDS = {
    "ENTER", "CLEAR",
    "PF1", "PF2", "PF3", "PF4", "PF5", "PF6", "PF7", "PF8", "PF9",
    "PF10", "PF11", "PF12", "PF13", "PF14", "PF15", "PF16", "PF17",
    "PF18", "PF19", "PF20", "PF21", "PF22", "PF23", "PF24",
    "PA1", "PA2", "PA3",
}


class MainframeSession:
    """One persistent TN3270 session, lazy-connected, auto-reconnect on broken pipe."""

    # Hard cap on consecutive password-rejection events per userid per process.
    # RACF typically revokes a userid after 3 consecutive bad-password attempts;
    # we stop at 2 so an operator can correct the credential before reaching
    # the revoke threshold. Reset to 0 on successful login.
    MAX_PASSWORD_FAILURES = 2

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._client: Optional[P3270Client] = None  # type: ignore[type-arg]
        self._userid: str = cfg.userid or ""
        self._lock = threading.RLock()
        self._last_screen: str = ""
        self._password_failures: dict[str, int] = {}

    # ── lifecycle ───────────────────────────────────────────────────────
    def _build_client(self) -> P3270Client:  # type: ignore[type-arg]
        if P3270Client is None:
            raise SessionError("p3270 not importable; ensure s3270 is installed")
        kwargs = dict(
            hostName=self._cfg.mainframe.host,
            hostPort=str(self._cfg.mainframe.port),
            modelName=self._cfg.mainframe.model,
            codePage=self._cfg.mainframe.code_page,
            enableTLS="yes" if self._cfg.mainframe.tls else "no",
            timeoutInSec=self._cfg.session.connect_timeout,
        )
        if self._cfg.mainframe.s3270_path:
            kwargs["path"] = self._cfg.mainframe.s3270_path
        return P3270Client(**kwargs)

    def connect(self) -> str:
        with self._lock:
            if self._client and self._client.isConnected():
                return "already connected"
            self._client = self._build_client()
            ok = self._client.connect()
            if not ok:
                self._client = None
                raise SessionError(
                    f"connect to {self._cfg.mainframe.host}:{self._cfg.mainframe.port} failed"
                )
            try:
                self._client.waitForField()
            except Exception:
                pass
            return (
                f"connected {self._cfg.mainframe.host}:{self._cfg.mainframe.port}"
            )

    def disconnect(self) -> str:
        with self._lock:
            if not self._client:
                return "not connected"
            # Attempt graceful TSO LOGOFF so the host releases the userid promptly.
            # If we are inside ISPF, exit it first with `=X` so the LOGOFF command
            # reaches the TSO READY prompt rather than being typed into a panel.
            if self._userid:
                try:
                    if self._client.isConnected():
                        screen = self._client.getScreen() or ""
                        if "ISPF" in screen.upper() and "READY" not in screen.upper():
                            self._client.sendText("=X")
                            self._client.sendEnter()
                            time.sleep(0.6)
                            try:
                                self._client.waitForField()
                            except Exception:
                                pass
                        self._client.sendText("LOGOFF")
                        self._client.sendEnter()
                        time.sleep(0.6)
                except Exception as e:  # pragma: no cover
                    logger.debug("graceful LOGOFF send raised %s", e)
            try:
                self._client.disconnect()
                self._client.endSession()
            except Exception as e:  # pragma: no cover
                logger.debug("disconnect raised %s", e)
            self._client = None
            return "disconnected"

    def is_connected(self) -> bool:
        with self._lock:
            return bool(self._client and self._client.isConnected())

    def ensure_connected(self) -> None:
        with self._lock:
            if self._client and self._client.isConnected():
                return
            if self._client:
                try:
                    self._client.endSession()
                except Exception:
                    pass
                self._client = None
            self.connect()
            if self._userid:
                self.login(self._userid)

    # ── auth ────────────────────────────────────────────────────────────
    def login(self, userid: str) -> str:
        with self._lock:
            failures = self._password_failures.get(userid, 0)
            if failures >= self.MAX_PASSWORD_FAILURES:
                raise LoginError(
                    f"refusing to retry: {userid} has had {failures} consecutive "
                    f"password failure(s) this session (cap={self.MAX_PASSWORD_FAILURES}). "
                    "Verify the credential and restart the process before retrying — "
                    "another failed attempt risks RACF revoke."
                )
            if not self._client or not self._client.isConnected():
                self.connect()
            assert self._client is not None
            password = keyring.get_password(KEYRING_SERVICE, userid)
            if not password:
                raise LoginError(
                    f"no password in keyring for service '{KEYRING_SERVICE}' user '{userid}'"
                )

            self._userid = userid
            client = self._client

            for attempt, mark_reconnect in enumerate((False, True)):
                # Drive to the TSO/E LOGON panel from wherever we are (welcome screen,
                # recovery prompt, or rejected-logon scrollback).
                self._drive_to_tso_logon_panel(userid)

                # Cursor is parked in Password field by z/OS. Type, optionally tab to
                # the Reconnect option and stamp 'S' to re-attach a dangling session.
                client.sendText(password)
                if mark_reconnect:
                    # From Password: 10 Tabs to reach the Reconnect option mark
                    # (New Password, Procedure, Group Ident, Acct Nmbr, Size, Perform,
                    #  Command, Nomail mark, Nonotice mark, Reconnect mark).
                    for _ in range(10):
                        client.sendTab()
                    client.sendText("S")
                client.sendEnter()

                # Allow the host time to process and emit a result.
                time.sleep(1.0)
                try:
                    client.waitForField()
                except Exception:
                    pass
                screen = client.getScreen() or ""
                upper = screen.upper()

                if "ALREADY LOGGED ON" in upper or "IKJ56425I" in upper:
                    if attempt == 0:
                        # Retry with Reconnect mark.
                        continue
                    raise LoginError(
                        f"userid {userid} already logged on and Reconnect attempt rejected"
                    )
                break

            # Skip past PROC / ACCT messages → wait for TSO READY or any ISPF panel.
            # "RECONNECT SUCCESSFUL" is only a partial signal: another ENTER may be
            # needed to reach the actual ISPF panel or TSO READY beneath it.
            for _ in range(20):
                try:
                    client.waitForField()
                except Exception:
                    pass
                screen = client.getScreen() or ""
                upper = screen.upper()
                if self._login_rejected(upper):
                    self._password_failures[userid] = (
                        self._password_failures.get(userid, 0) + 1
                    )
                    raise LoginError(
                        f"RACF logon rejected for {userid} "
                        f"(consecutive failures: {self._password_failures[userid]}/"
                        f"{self.MAX_PASSWORD_FAILURES}): see screen"
                    )
                if self._at_tso_ready(upper) or self._inside_ispf(upper):
                    break
                client.sendEnter()
                time.sleep(self._cfg.session.keystroke_delay)
            else:
                raise LoginError("logon never reached READY/ISPF")

            # If the reconnect landed on a stale TSO recovery prompt (from a prior
            # session that died mid-command), abort it with PA1 so callers find a
            # clean state.
            for _ in range(4):
                screen = client.getScreen() or ""
                upper = screen.upper()
                if (
                    "REENTER THIS OPERAND" in upper
                    or "IKJ56700A ENTER" in upper
                    or "IKJ56702I INVALID" in upper
                ):
                    client.sendPA(1)
                    time.sleep(0.4)
                    try:
                        client.waitForField()
                    except Exception:
                        pass
                    continue
                break

            # Reset consecutive-failure counter on success.
            self._password_failures[userid] = 0
            return f"logged in as {userid}"

    # ── login helpers ───────────────────────────────────────────────────
    @staticmethod
    def _at_password_prompt(upper: str) -> bool:
        # TSO/E LOGON panel field marker, not the generic word PASSWORD which appears in welcome banners.
        return "PASSWORD  ===>" in upper or "ENTER CURRENT PASSWORD" in upper or "TSO/E LOGON" in upper

    @staticmethod
    def _at_tso_ready(upper: str) -> bool:
        # READY appears as its own token, not as part of another word.
        return any(line.strip() == "READY" for line in upper.splitlines())

    @staticmethod
    def _inside_ispf(upper: str) -> bool:
        """True if the current screen looks like any ISPF panel.

        Detects via the canonical ISPF function-key footer ("F1=Help" + "F3=Exit") or
        the standard panel chrome ("ISPF PRIMARY OPTION MENU", "DATA SET LIST UTILITY",
        "DSLIST", "EDIT", "BROWSE"). Broader than checking only the Primary Menu so
        that Reconnect into a deep panel still counts as a successful login.
        """
        markers = (
            "ISPF PRIMARY OPTION MENU",
            "DATA SET LIST UTILITY",
            "DSLIST",
            "F1=HELP",
            "F3=EXIT",
        )
        return any(m in upper for m in markers)

    @staticmethod
    def _login_rejected(upper: str) -> bool:
        # IKJ56425I (already logged on) is intentionally NOT here: it is handled by the
        # retry path in _drive_to_password_prompt, and stale copies may linger in
        # the scrollback after a successful recovery.
        markers = (
            "IKJ56420I",            # userid not authorized / not valid
            "PASSWORD NOT AUTHORIZED",
            "PASSWORD HAS EXPIRED",
            "USERID REVOKED",
            "ICH408I",              # generic RACF auth failure
        )
        return any(m in upper for m in markers)

    def _drive_to_tso_logon_panel(self, userid: str) -> None:
        """Get from welcome / recovery prompt to the TSO/E LOGON panel."""
        assert self._client is not None
        client = self._client

        for attempt in range(4):
            try:
                client.waitForField()
            except Exception:
                pass
            screen = client.getScreen() or ""
            upper = screen.upper()

            # The "password-ready" state is either a full TSO/E LOGON panel
            # (z/OS) or a single-line "ENTER CURRENT PASSWORD FOR <userid>"
            # prompt (MVS 3.8j / TK5 and older systems). Either accepts a
            # password as the next input.
            if self._at_password_prompt(upper):
                return

            if "ENTER LOGON OR LOGOFF" in upper or "IKJ56400A" in upper:
                client.sendText(f"LOGON {userid}")
                client.sendEnter()
                time.sleep(0.5)
                continue

            if attempt == 0:
                client.sendText(f"LOGON {userid}")
                client.sendEnter()
                time.sleep(0.5)
                continue

            time.sleep(0.5)

        try:
            client.waitForField()
        except Exception:
            pass
        screen = client.getScreen() or ""
        if not self._at_password_prompt(screen.upper()):
            raise LoginError("did not reach a password prompt (TSO/E LOGON panel or direct)")

    def _submit_password(self, password: str) -> None:
        """Type password into the TSO/E LOGON panel.

        Also marks the Reconnect option with 'S' so an existing dangling session is
        re-attached instead of rejected with IKJ56425I.

        Uses field-relative navigation (moveToFirstInputField + sendTab) because the
        Password field on the TSO/E LOGON panel is protected/unprotected in ways that
        make raw moveTo fragile.
        """
        assert self._client is not None
        client = self._client

        screen = client.getScreen() or ""
        upper = screen.upper()

        if "TSO/E LOGON" not in upper:
            # Generic prompt: just type and enter.
            client.sendText(password)
            client.sendEnter()
            return

        # Field order on the TSO/E LOGON panel:
        #   1: Userid (pre-filled), 2: Password, 3: New Password,
        #   4: Procedure, 5: Group Ident, 6: Acct Nmbr, 7: Size,
        #   8: Perform, 9: Command, 10-13: option marks (Nomail, Nonotice, Reconnect, OIDcard).
        client.moveToFirstInputField()
        client.sendTab()             # → Password
        client.delField()
        client.sendText(password)

        # Tab forward to the Reconnect option mark and stamp 'S' so dangling
        # sessions are re-attached transparently.
        # Skips: New Password, Procedure, Group Ident, Acct Nmbr, Size, Perform,
        # Command, Nomail, Nonotice → 9 tabs lands on Reconnect.
        for _ in range(9):
            client.sendTab()
        client.sendText("S")

        client.sendEnter()

    # ── screen IO ───────────────────────────────────────────────────────
    def get_raw_screen(self) -> str:
        with self._lock:
            if not self._client:
                raise SessionError("not connected")
            screen = self._client.getScreen() or ""
            self._last_screen = screen
            return screen

    def get_formatted_screen(self) -> str:
        return format_screen(self.get_raw_screen())

    def send_text(self, text: str) -> None:
        with self._lock:
            if not self._client:
                raise SessionError("not connected")
            self._client.sendText(text)
            time.sleep(self._cfg.session.keystroke_delay)

    def send_aid(self, key: str) -> None:
        key = key.upper().strip()
        if key not in VALID_AIDS:
            raise ValueError(f"invalid AID key: {key}")
        with self._lock:
            if not self._client:
                raise SessionError("not connected")
            client = self._client
            if key == "ENTER":
                client.sendEnter()
            elif key == "CLEAR":
                client.clearScreen()
            elif key.startswith("PF"):
                client.sendPF(int(key[2:]))
            elif key.startswith("PA"):
                client.sendPA(int(key[2:]))
            try:
                client.waitForField()
            except Exception:
                pass
            time.sleep(self._cfg.session.keystroke_delay)

    # ── waits ───────────────────────────────────────────────────────────
    def wait_for_text(self, pattern: str, timeout: float = 10.0) -> bool:
        return self._wait_for_pattern(pattern, timeout)

    def _wait_for_pattern(self, pattern: str, timeout: float) -> bool:
        if not pattern:
            return False
        needle = pattern.upper()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._client:
                    return False
                try:
                    self._client.waitForField()
                except Exception:
                    pass
                screen = self._client.getScreen() or ""
            if needle in screen.upper():
                self._last_screen = screen
                return True
            time.sleep(0.25)
        return False

    def wait_for_change(self, timeout: float = 10.0) -> bool:
        with self._lock:
            baseline = "\n".join(normalize_screen(self._last_screen or ""))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._client:
                    return False
                try:
                    self._client.waitForField()
                except Exception:
                    pass
                current_raw = self._client.getScreen() or ""
            current = "\n".join(normalize_screen(current_raw))
            if current != baseline:
                self._last_screen = current_raw
                return True
            time.sleep(0.25)
        return False

    def status_summary(self) -> str:
        with self._lock:
            connected = self.is_connected()
        host = self._cfg.mainframe.host
        port = self._cfg.mainframe.port
        return (
            f"host={host}:{port} connected={connected} userid={self._userid or '?'}"
            f" mode={self._cfg.mode}"
        )

    @property
    def userid(self) -> str:
        return self._userid


def require_wait(ok: bool, what: str) -> None:
    if not ok:
        raise ScreenTimeout(f"timeout waiting for {what}")
