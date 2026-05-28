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
from .exceptions import (
    ConnectTimeout,
    LoginError,
    LoginTimeout,
    ScreenTimeout,
    SessionError,
)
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
        # Last reached login milestone — surfaced in LoginTimeout messages
        # and logged at each transition so a future hang shows where it
        # wedged even if login() never returns.
        self._login_state: str = "init"
        # Same idea for the session-establish phase (connect + scrub),
        # surfaced in ConnectTimeout messages.
        self._phase_state: str = "init"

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
            # s3270 per-call wait. Short (field_wait_seconds, default 10)
            # so a TCP-up/no-3270-field host fails fast instead of
            # blocking the old 30s per waitForField.
            timeoutInSec=int(
                getattr(self._cfg.session, "field_wait_seconds", None)
                or self._cfg.session.connect_timeout
            ),
        )
        if self._cfg.mainframe.s3270_path:
            kwargs["path"] = self._cfg.mainframe.s3270_path
        return P3270Client(**kwargs)

    def _set_phase_state(self, state: str) -> None:
        """Record + log the current establish-phase milestone, surfaced in
        ConnectTimeout messages and persisted in logs even if connect()
        never returns."""
        self._phase_state = state
        logger.info("establish state: %s", state)

    # Max stale-prompt scrub cycles before we declare the screen un-settleable.
    SCRUB_MAX_CYCLES = 5
    # Max TCP (re)connect attempts in the establish path. One initial + one
    # retry; beyond that we fail rather than loop spawning s3270 forever.
    ESTABLISH_MAX_CONNECTS = 2

    def connect(self) -> str:
        """Open a TN3270 session within a hard establish budget.

        The establish drive (TCP connect → initial screen → stale-prompt
        scrub) runs on a worker thread; the caller waits up to
        ``session.connect_timeout_seconds``. If the drive is still running
        after the budget — a wedged s3270 or a banner that won't settle —
        the subprocess is gracefully closed + reaped and ConnectTimeout is
        raised. connect() can no longer loop or block indefinitely.

        Combined-budget note (requirement 5): a full session open is
        connect() then login(). Each phase is independently capped, so the
        chain cannot exceed connect_timeout_seconds + login_timeout_seconds
        (default 45 + 60 = 105 s). Neither wrapper can be bypassed: connect
        returns/raises within its budget before login is ever called.
        """
        with self._lock:
            if self._client and self._client.isConnected():
                return "already connected"

            budget = float(getattr(self._cfg.session, "connect_timeout_seconds", 45.0))
            outcome: dict[str, object] = {}

            def _worker() -> None:
                try:
                    outcome["value"] = self._establish(budget)
                except BaseException as e:  # captured; re-raised on caller thread
                    outcome["error"] = e

            self._set_phase_state("establish-start")
            worker = threading.Thread(target=_worker, name="establish", daemon=True)
            worker.start()
            worker.join(budget + 0.5)

            if worker.is_alive():
                logger.warning(
                    "connect() exceeded %.1fs budget at state '%s'; tearing down s3270",
                    budget, self._phase_state,
                )
                self._teardown_after_login_failure()
                raise ConnectTimeout(
                    f"connect exceeded {budget:.0f}s budget; last reached state: "
                    f"'{self._phase_state}'. s3270 torn down gracefully."
                )

            if "error" in outcome:
                self._teardown_after_login_failure()
                raise outcome["error"]  # type: ignore[misc]

            return outcome["value"]  # type: ignore[return-value]

    def _establish(self, budget: float) -> str:
        """TCP connect + initial wait + scrub, deadline-aware. Runs on the
        establish worker thread; never acquires self._lock (caller holds
        it). Bounds the (re)connect attempts so a flapping link can't spawn
        s3270 forever."""
        deadline = time.monotonic() + budget

        # Bounded (re)connect — at most ESTABLISH_MAX_CONNECTS attempts.
        ok = False
        for attempt in range(self.ESTABLISH_MAX_CONNECTS):
            self._set_phase_state(
                "tcp-connect" if attempt == 0 else f"tcp-reconnect({attempt})"
            )
            if self._client is not None:
                # Reap the prior (failed) client before respawning s3270.
                try:
                    self._client.endSession()
                except Exception:
                    pass
            self._client = self._build_client()
            ok = bool(self._client.connect())
            if ok:
                break
            if time.monotonic() > deadline:
                break
        if not ok:
            self._client = None
            raise SessionError(
                f"connect to {self._cfg.mainframe.host}:{self._cfg.mainframe.port} "
                f"failed after {self.ESTABLISH_MAX_CONNECTS} attempt(s)"
            )

        self._set_phase_state("initial-screen")
        self._wait_initial_field(deadline)

        # Hercules IPL banner → one disconnect+reconnect to reach the real
        # ADCD logon screen (confirmed-correct recovery). No-op on a normal
        # ADCD welcome.
        self._dismiss_hercules_banner(deadline)

        # Pre-flight: scrub leftover prompts from a prior session's dirty
        # exit so the next login() lands on a clean welcome. Bounded by both
        # the cycle cap and the establish deadline.
        self._scrub_stale_prompts(deadline)

        self._set_phase_state("establish-complete")
        return f"connected {self._cfg.mainframe.host}:{self._cfg.mainframe.port}"

    @staticmethod
    def _is_hercules_banner(screen: str) -> bool:
        """True if the screen is the Hercules emulator IPL/console banner
        rather than a mainframe logon screen. Signature text from the
        Hercules console splash."""
        u = (screen or "").upper()
        if "MY PC THINKS IT'S A MAINFRAME" in u:
            return True
        if "ROGER BOWLER" in u:
            return True
        if "ESA/390" in u and "Z/ARCHITECTURE" in u:
            return True
        if "HERCULES" in u and ("S/370" in u or "EMULATOR" in u or "VERSION" in u):
            return True
        return False

    def _reconnect_once(self) -> None:
        """Tear down the current connection (bounded) and open a fresh one.
        Used to drive past the Hercules IPL banner. Raises SessionError if
        the new TCP connect fails."""
        old = self._client
        if old is not None:
            self._close_client(old)
        self._client = self._build_client()
        if not bool(self._client.connect()):
            self._client = None
            raise SessionError(
                f"reconnect to {self._cfg.mainframe.host}:{self._cfg.mainframe.port} "
                "to drive past the Hercules banner failed"
            )

    # Fresh new-session reconnects to bypass the Hercules splash. The
    # splash is X SYSTEM keyboard-locked — keys don't advance it; only a
    # brand-new TN3270 session reaches the ADCD logon. The host can flap
    # between presenting the splash and the logon, so we retry a few
    # fresh connects. Budget arithmetic: initial field wait (~10s) +
    # N × (clean close + new connect + field wait ~10s). With N=4 the
    # worst case is well inside connect_timeout_seconds=90.
    BANNER_RECONNECT_MAX_ATTEMPTS = 4

    def _dismiss_hercules_banner(self, deadline: float) -> None:
        """Bypass the Hercules emulator splash by opening fresh sessions.

        The splash ("My PC thinks it's a MAINFRAME", S/370 ESA/390 …) is
        presented X SYSTEM keyboard-locked. Keys do NOT advance it (an
        in-place CLEAR/ENTER just wedges waitForField, since no field is
        ever presented). The operator-confirmed recovery is to open a
        NEW SESSION — and because the host flaps between splash and
        logon, we retry up to BANNER_RECONNECT_MAX_ATTEMPTS fresh
        new-session reconnects. Each reconnect cleanly closes the prior
        s3270 (FIX-1 _close_client, force-kill fallback → no PID
        accumulation) before spawning the next. A normal ADCD welcome is
        left untouched.
        """
        client = self._client
        assert client is not None
        if not self._is_hercules_banner(client.getScreen() or ""):
            return  # normal logon screen — unaffected

        self._set_phase_state("hercules-banner-detected")
        for attempt in range(1, self.BANNER_RECONNECT_MAX_ATTEMPTS + 1):
            if time.monotonic() > deadline:
                break
            self._set_phase_state(f"reconnect-attempt-{attempt}")
            self._reconnect_once()  # bounded close + brand-new connect
            self._wait_initial_field(deadline)
            screen = (self._client.getScreen() or "") if self._client else ""
            if not self._is_hercules_banner(screen):
                self._set_phase_state("adcd-logon")
                return
            self._set_phase_state(f"banner-persists-attempt-{attempt}")

        self._set_phase_state("all-attempts-exhausted-fail")
        self._last_screen = (self._client.getScreen() or "") if self._client else ""
        raise ConnectTimeout(
            f"Hercules banner persisted after {self.BANNER_RECONNECT_MAX_ATTEMPTS} "
            "fresh reconnects; host may be mid-IPL or flapping "
            f"(state '{self._phase_state}')"
        )

    def _wait_initial_field(self, deadline: float) -> None:
        """Wait for the host to present a usable 3270 screen, fast-failing
        when it doesn't.

        ``waitForField`` is bounded by the s3270 per-call wait
        (field_wait_seconds, ~10s). If after that wait the screen is still
        blank/whitespace-only, the host accepted the TCP connection but
        never drove a 3270 field — a VTAM/terminal-layer outage. Rather
        than fall through to the scrub loop and burn the rest of the
        establish budget on a screen that will never settle, fail
        immediately with a specific message. The 45s establish ceiling
        remains the hard backstop above this.
        """
        client = self._client
        assert client is not None
        try:
            client.waitForField()
        except Exception:
            pass
        screen = client.getScreen() or ""
        if not screen.strip():
            field_wait = getattr(self._cfg.session, "field_wait_seconds", 10.0)
            self._last_screen = screen
            raise ConnectTimeout(
                f"host accepted TCP but presented no 3270 field within "
                f"{float(field_wait):.0f}s — VTAM/terminal layer may be "
                f"unavailable (state '{self._phase_state}')"
            )
        if time.monotonic() > deadline:
            self._last_screen = screen
            raise ConnectTimeout(
                f"establish wedged at state '{self._phase_state}'; last screen:\n"
                f"{screen[:800]}"
            )

    def _scrub_stale_prompts(self, deadline: float | None = None) -> None:
        """Auto-recover the freshly-connected session from stuck prompts
        left by a previous dirty exit.

        Recognised states and the recovery action:
          * IKJ56718A / IKJ56703A REENTER THIS OPERAND   → PA1 (abort partial cmd)
          * IKJ56700A ENTER A SYSTEM OUTPUT CLASS        → PA1 (abort PRINTDS prompt)
          * Hercules version banner / "INPUT NOT RECOGNIZED" → CLEAR
          * Any panel where READY is visible             → no action

        Bounded to ``SCRUB_MAX_CYCLES`` iterations AND (when supplied) the
        establish ``deadline``. If the screen still shows a stuck-prompt
        marker after the cap, or the deadline is exceeded mid-scrub, the
        last screen is captured and ConnectTimeout is raised — the loop
        never CLEARs forever (the failure mode seen on the last live hang,
        where connect+scrub looped re-issuing CLEAR).
        """
        client = self._client
        if client is None:
            return
        for cycle in range(self.SCRUB_MAX_CYCLES):
            self._set_phase_state(f"scrub-cycle-{cycle}")
            try:
                client.waitForField()
            except Exception:
                pass
            if deadline is not None and time.monotonic() > deadline:
                self._last_screen = client.getScreen() or ""
                raise ConnectTimeout(
                    f"scrub wedged at cycle {cycle} (state '{self._phase_state}'); "
                    f"last screen:\n{self._last_screen[:800]}"
                )
            screen = client.getScreen() or ""
            upper = screen.upper()
            if (
                "IKJ56718A" in upper
                or "IKJ56703A" in upper
                or "IKJ56700A" in upper
                or "IKJ56702I" in upper
                or "REENTER THIS OPERAND" in upper
                or "ENTER A SYSTEM OUTPUT CLASS" in upper
            ):
                try:
                    client.sendPA(1)
                except Exception:
                    pass
                time.sleep(0.3)
                continue
            if "HERCULES VERSION" in upper or "INPUT NOT RECOGNIZED" in upper:
                try:
                    client.clearScreen()
                except Exception:
                    pass
                time.sleep(0.3)
                continue
            # No stuck-prompt markers found — settled, done.
            return

        # Cap exhausted while the screen still shows a stuck prompt. Don't
        # keep CLEARing forever — capture state and fail the establish.
        self._last_screen = (client.getScreen() or "")
        raise ConnectTimeout(
            f"stale-prompt scrub did not settle after {self.SCRUB_MAX_CYCLES} "
            f"cycles (state '{self._phase_state}'); last screen:\n"
            f"{self._last_screen[:800]}"
        )

    def disconnect(self) -> str:
        """Drive the session to a clean LOGOFF before tearing down the socket.

        Three-step protocol:
          1. Navigate to TSO READY from whatever state we're in. Handles ISPF
             panels (PF3 unwind), the =X log-disposition panel (set Process
             Option = 2), and stuck panels in general. Bounded to 8 PF3s.
          2. At READY, send LOGOFF and wait for the host's logon banner
             ("Logon ===>" / "ENTER LOGON OR LOGOFF") to confirm RACF
             released the userid.
          3. If READY can't be reached, fall back: type LOGOFF blindly at the
             current input field, mark the cleanup as "dirty" in the return
             string, and break the TCP connection anyway. The "dirty" tag
             ends up in the audit log via the tool_wrapper outcome.

        Returns "disconnected (clean)" or "disconnected (dirty)" or
        "not connected".
        """
        with self._lock:
            if not self._client:
                return "not connected"
            status = "clean"
            if self._userid:
                try:
                    if self._client.isConnected():
                        status = self._graceful_logoff()
                except Exception as e:  # pragma: no cover
                    logger.debug("graceful logoff raised %s", e)
                    status = "dirty"
            # Bounded subprocess close: graceful, then force-kill if s3270
            # is wedged so disconnect() itself can never hang.
            how = self._close_client(self._client)
            if how == "forced" and status == "clean":
                status = "dirty"  # forced kill means the close wasn't clean
            self._client = None
            return f"disconnected ({status})"

    # ── logoff orchestration ────────────────────────────────────────────
    LOGOFF_MAX_PF3 = 8
    LOGOFF_BANNER_RETRIES = 8

    def _graceful_logoff(self) -> str:
        """Navigate to READY, LOGOFF, verify banner. Returns "clean" or "dirty"."""
        client = self._client
        assert client is not None

        # Step 1: navigate to READY.
        reached_ready = self._navigate_to_ready()

        if reached_ready:
            client.sendText("LOGOFF")
            client.sendEnter()
            # Step 2: wait for logon banner to confirm session released.
            for _ in range(self.LOGOFF_BANNER_RETRIES):
                time.sleep(0.4)
                try:
                    client.waitForField()
                except Exception:
                    pass
                screen = client.getScreen() or ""
                if self._at_logon_banner(screen):
                    return "clean"
            return "dirty"

        # Step 3: fallback — type LOGOFF at whatever input is current.
        try:
            client.sendText("LOGOFF")
            client.sendEnter()
            time.sleep(0.6)
        except Exception:
            pass
        return "dirty"

    def _navigate_to_ready(self) -> bool:
        """PF3 the session toward TSO READY, dismissing the log-disposition
        panel along the way. Returns True if READY was reached.
        """
        client = self._client
        assert client is not None
        for _ in range(self.LOGOFF_MAX_PF3):
            try:
                client.waitForField()
            except Exception:
                pass
            screen = client.getScreen() or ""
            rows = screen.splitlines()
            if any(line.strip() == "READY" for line in rows):
                return True
            upper = screen.upper()
            if "PROCESS OPTION" in upper or "LOG DATA SET" in upper:
                self._dismiss_log_disposition_panel()
                time.sleep(0.5)
                continue
            client.sendPF(3)
            time.sleep(0.4)
        # One last poll in case the final PF3 just landed us at READY.
        screen = client.getScreen() or ""
        return any(line.strip() == "READY" for line in screen.splitlines())

    def _dismiss_log_disposition_panel(self) -> None:
        """Set Process Option = 2 (delete log without printing) and ENTER."""
        client = self._client
        assert client is not None
        screen = client.getScreen() or ""
        for r, line in enumerate(screen.splitlines(), start=1):
            idx = line.find("Process Option")
            if idx < 0:
                continue
            col = self._dispose_field_col(line, idx + len("Process Option"))
            try:
                client.moveTo(r, col)
                client.delField()
                client.sendText("2")
            except Exception:
                pass
            client.sendEnter()
            return
        # If the label isn't on screen, a bare ENTER may still advance.
        client.sendEnter()

    @staticmethod
    def _dispose_field_col(line: str, after: int) -> int:
        """1-based input col after a label. Same shape as the ISPF helper:
        dot-leader, arrow marker, or plain whitespace.
        """
        import re

        tail = line[after:]
        arrow = re.match(r"\s*=+>\s*", tail)
        if arrow:
            return after + arrow.end() + 1
        dot = re.match(r"(?:\s\.)+\s", tail)
        if dot:
            return after + dot.end() + 1
        i = 0
        while i < len(tail) and tail[i] == " ":
            i += 1
        return after + i + 1

    @staticmethod
    def _at_logon_banner(screen: str) -> bool:
        """True if the screen shows the post-LOGOFF logon banner."""
        upper = screen.upper()
        if "LOGON ===>" in upper:
            return True
        if "IKJ56400A" in upper:  # ENTER LOGON OR LOGOFF
            return True
        # TK5 banner sometimes returns to the welcome graphic with "TK5".
        if "MVS 3.8J" in upper and "LOGON" in upper:
            return True
        # ADCD post-LOGOFF returns to the VTAM welcome screen showing the
        # explicit LOGON instruction. Either of these markers means the
        # session is fully released.
        if 'ENTER "LOGON"' in upper or "ENTER 'LOGON'" in upper:
            return True
        if "APPLICATION DEVELOPER SYSTEM" in upper and "LOGON" in upper:
            return True
        # TSO/E LOGOFF complete message.
        if "IKJ56450I" in upper:
            return True
        return False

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
    def _set_login_state(self, state: str) -> None:
        """Record + log the current login milestone. The last value set
        is surfaced in LoginTimeout messages and persists in logs even
        if login() never returns (the diagnostic missing on the last
        hang)."""
        self._login_state = state
        logger.info("login state: %s", state)

    def _bounded_wait(self, deadline: float) -> None:
        """waitForField, then enforce the running login deadline.

        ``waitForField`` itself can block up to the s3270 connect_timeout;
        this can't preempt a call already in flight, but it bounds the
        drive BETWEEN steps so one slow-but-returning step can't silently
        chain into a multi-minute total. On overrun it raises a
        ScreenTimeout that captures the last screen so the wedge point is
        visible.
        """
        client = self._client
        assert client is not None
        try:
            client.waitForField()
        except Exception:
            pass
        if time.monotonic() > deadline:
            self._last_screen = client.getScreen() or ""
            raise ScreenTimeout(
                f"login step wedged at state '{self._login_state}'; last screen:\n"
                f"{self._last_screen[:800]}"
            )

    @staticmethod
    def _force_kill_client(client) -> None:
        """Force-terminate the s3270 subprocess directly via its Popen
        handle. Used when the graceful close (disconnect/endSession) hangs
        because s3270 is wedged on its pipe. terminate → wait → kill →
        wait, all best-effort and safe on an already-dead process."""
        subpro = getattr(getattr(client, "s3270", None), "subpro", None)
        if subpro is None:
            return
        try:
            subpro.terminate()
        except Exception:
            pass
        try:
            subpro.wait(timeout=2.0)
            return
        except Exception:
            pass
        try:
            subpro.kill()
        except Exception:
            pass
        try:
            subpro.wait(timeout=2.0)
        except Exception:
            pass

    def _close_client(self, client) -> str:
        """Bounded graceful close with force-kill fallback.

        Runs the graceful TN3270 close (``disconnect`` then ``endSession``)
        on a worker thread and waits ``session.teardown_timeout_seconds``.
        Those calls block on an s3270 pipe read for the reply; a wedged
        s3270 makes them hang forever. On overrun the s3270 subprocess is
        force-killed via its Popen handle so no PID leaks and the caller
        never blocks past the budget. Returns 'graceful' or 'forced'.
        """
        if client is None:
            return "graceful"
        budget = float(getattr(self._cfg.session, "teardown_timeout_seconds", 10.0))

        def _graceful() -> None:
            # disconnect: clean TN3270 close (orphan mitigation — lets the
            # host release the session instead of waiting out the timeout).
            try:
                client.disconnect()
            except Exception as e:  # pragma: no cover - best-effort
                logger.debug("graceful disconnect raised %s", e)
            # endSession: reap the s3270 subprocess via its Quit command.
            try:
                client.endSession()
            except Exception as e:  # pragma: no cover
                logger.debug("endSession raised %s", e)

        worker = threading.Thread(target=_graceful, name="s3270-close", daemon=True)
        worker.start()
        worker.join(budget)
        if worker.is_alive():
            logger.warning(
                "graceful s3270 close exceeded %.1fs; force-killing subprocess",
                budget,
            )
            self._force_kill_client(client)
            return "forced"
        logger.info("s3270 closed gracefully")
        return "graceful"

    def _teardown_after_login_failure(self) -> None:
        """Tear down the client after a failed or timed-out login/connect.

        Uses the bounded :meth:`_close_client`: a graceful TN3270 close
        (disconnect → endSession) is attempted first — orphan mitigation,
        since a clean close lets RACF/TSO release the session promptly —
        but it is capped by teardown_timeout_seconds and falls back to a
        direct subprocess force-kill if s3270 is wedged. Either way the
        client reference is cleared so no PID leaks.
        """
        client = self._client
        if client is None:
            return
        self._close_client(client)
        self._client = None

    def login(self, userid: str) -> str:
        """Log in to TSO as ``userid`` within a hard time budget.

        The login drive runs on a worker thread; the caller waits up to
        ``session.login_timeout_seconds``. If the drive is still running
        after the budget (a wedged s3270 blocking a wait primitive), the
        subprocess is gracefully closed + reaped and LoginTimeout is
        raised — login can no longer block indefinitely. Any drive
        failure (timeout, unexpected screen, exception) takes the same
        graceful-teardown path to minimise host-side orphan creation.
        """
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
            budget = float(getattr(self._cfg.session, "login_timeout_seconds", 60.0))
            outcome: dict[str, object] = {}

            def _worker() -> None:
                try:
                    outcome["value"] = self._login_drive(userid, password, budget)
                except BaseException as e:  # captured; re-raised on the caller thread
                    outcome["error"] = e

            self._set_login_state("starting")
            worker = threading.Thread(target=_worker, name="login-drive", daemon=True)
            worker.start()
            # Join slightly past the drive's own deadline so the drive's
            # in-band ScreenTimeout fires first when it can; the hard cap
            # below only triggers when the drive is blocked inside s3270.
            worker.join(budget + 0.5)

            if worker.is_alive():
                logger.warning(
                    "login() exceeded %.1fs budget at state '%s'; tearing down s3270",
                    budget, self._login_state,
                )
                self._teardown_after_login_failure()
                raise LoginTimeout(
                    f"login exceeded {budget:.0f}s budget; last reached state: "
                    f"'{self._login_state}'. s3270 torn down gracefully."
                )

            if "error" in outcome:
                # Graceful teardown on ANY failure path, then re-raise.
                self._teardown_after_login_failure()
                raise outcome["error"]  # type: ignore[misc]

            # Success: reset the consecutive-failure counter.
            self._password_failures[userid] = 0
            return outcome["value"]  # type: ignore[return-value]

    def _login_drive(self, userid: str, password: str, budget: float) -> str:
        """The actual LOGON-panel drive. Runs on a worker thread under a
        deadline; raises LoginError / ScreenTimeout on failure. Never
        acquires self._lock (the caller already holds it)."""
        client = self._client
        assert client is not None
        deadline = time.monotonic() + budget
        self._set_login_state("connected")

        for attempt, mark_reconnect in enumerate((False, True)):
            # Drive to the TSO/E LOGON panel from wherever we are (welcome screen,
            # recovery prompt, or rejected-logon scrollback).
            self._set_login_state(f"logon-panel(attempt={attempt})")
            self._drive_to_tso_logon_panel(userid)

            # Cursor is parked in Password field by z/OS. Type, optionally tab to
            # the Reconnect option and stamp 'S' to re-attach a dangling session.
            self._set_login_state("password-prompt")
            client.sendText(password)
            if mark_reconnect:
                # From Password: 10 Tabs to reach the Reconnect option mark
                # (New Password, Procedure, Group Ident, Acct Nmbr, Size, Perform,
                #  Command, Nomail mark, Nonotice mark, Reconnect mark).
                for _ in range(10):
                    client.sendTab()
                client.sendText("S")
            client.sendEnter()
            self._set_login_state("password-sent")

            # Allow the host time to process and emit a result.
            time.sleep(1.0)
            self._bounded_wait(deadline)
            screen = client.getScreen() or ""
            upper = screen.upper()

            if "ALREADY LOGGED ON" in upper or "IKJ56425I" in upper:
                if attempt == 0:
                    # Retry with Reconnect mark.
                    self._set_login_state("reconnect-retry")
                    continue
                raise LoginError(
                    f"userid {userid} already logged on and Reconnect attempt rejected"
                )
            break

        # Skip past PROC / ACCT messages → wait for TSO READY or any ISPF panel.
        # "RECONNECT SUCCESSFUL" is only a partial signal: another ENTER may be
        # needed to reach the actual ISPF panel or TSO READY beneath it.
        self._set_login_state("post-logon-wait")
        for _ in range(20):
            self._bounded_wait(deadline)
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
        self._set_login_state("recovery-scrub")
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
                self._bounded_wait(deadline)
                continue
            break

        self._set_login_state("ready")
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
        """Get from welcome / recovery prompt to a password-ready state.

        Accepts both the IBM TSO/E LOGON panel and the older "ENTER CURRENT
        PASSWORD FOR <userid>" direct prompt as terminal states.

        Host states recognised and handled:
          * Hercules IPL banner / "INPUT NOT RECOGNIZED" (fresh TK5 connect
            lands here) → send CLEAR to advance to the VTAM Logon screen.
          * "Logon ===>" VTAM-style prompt (TK5/MVS 3.8j) → send LOGON <user>.
          * "ENTER LOGON OR LOGOFF" / IKJ56400A recovery prompt → send LOGON.
          * Already at password prompt → return immediately.
        """
        assert self._client is not None
        client = self._client

        for attempt in range(6):
            try:
                client.waitForField()
            except Exception:
                pass
            screen = client.getScreen() or ""
            upper = screen.upper()

            if self._at_password_prompt(upper):
                return

            # Fresh-boot TK5 / Hercules console banner: ENTER produces
            # "INPUT NOT RECOGNIZED"; CLEAR advances to the VTAM logon
            # screen with the "Logon ===>" prompt.
            if "HERCULES VERSION" in upper or "INPUT NOT RECOGNIZED" in upper:
                client.clearScreen()
                time.sleep(0.5)
                continue

            # VTAM-style Logon prompt (TK5/MVS 3.8j) — send LOGON command.
            if "LOGON ===>" in upper:
                client.sendText(f"LOGON {userid}")
                client.sendEnter()
                time.sleep(0.5)
                continue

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
