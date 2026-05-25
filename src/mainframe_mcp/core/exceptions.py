"""Exceptions raised by mainframe-mcp internals."""
from __future__ import annotations


class MainframeError(Exception):
    """Base class for all mainframe-mcp errors."""


class SessionError(MainframeError):
    """TN3270 session problem (not connected, broken pipe, login fail)."""


class LoginError(SessionError):
    """RACF login rejected or password missing."""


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
