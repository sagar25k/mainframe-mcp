"""Exceptions raised by mainframe-mcp internals."""
from __future__ import annotations


class MainframeError(Exception):
    """Base class for all mainframe-mcp errors."""


class SessionError(MainframeError):
    """TN3270 session problem (not connected, broken pipe, login fail)."""


class LoginError(SessionError):
    """RACF login rejected or password missing."""


class LoginTimeout(SessionError):
    """login() exceeded its total time budget and was torn down.

    Raised when the login drive thread is still running after
    ``session.login_timeout_seconds`` — typically because a wedged or
    very slow s3270 blocked a wait primitive. The s3270 subprocess is
    gracefully closed and reaped before this is raised.
    """


class ConnectTimeout(SessionError):
    """connect() session-establish phase exceeded its time budget.

    Covers the TCP connect + initial screen wait + stale-prompt scrub
    that run before login() takes over. Raised when the establish drive
    is still running after ``session.connect_timeout_seconds``, or when
    the scrub loop can't settle the screen within its iteration cap /
    the establish deadline. The s3270 subprocess is gracefully closed
    and reaped before this is raised.
    """


class ScreenTimeout(MainframeError):
    """wait_for_text / wait_for_change exceeded timeout."""


class PermissionDenied(MainframeError):
    """Write target violates scope rules."""


class RequiresConfirmation(MainframeError):
    """Change is confirm-tier; user must approve via confirm token."""


class RateLimitExceeded(MainframeError):
    """Token-bucket exhausted and acquire timed out."""


class AbendLockout(MainframeError):
    """Recent abend detected; auto-refuse N calls."""


class WriteVerificationFailed(MainframeError):
    """A write tool submitted a job but post-submit read-back proved the
    host-side state didn't change as intended.

    Causes:
      * IEBGENER / IEBUPDTE returned RC>=8 but JES purged the spool
        before we could parse the RC.
      * RACF denied UPDATE/ALTER on the target dataset; the job ran
        but did nothing.
      * JCL error materialised after spool retrieval.
      * Sequential vs partitioned mismatch.

    Whenever a write tool catches this it MUST roll back any local git
    commit made for the change and return an ERROR: response so the
    audit log captures the false-positive prevention.
    """

    def __init__(
        self,
        message: str,
        *,
        target: str | None = None,
        jobid: str | None = None,
        spool_tail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.target = target
        self.jobid = jobid
        self.spool_tail = spool_tail
