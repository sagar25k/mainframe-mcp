"""Session lifecycle tools: connect / login / disconnect / status / reconnect."""
from __future__ import annotations

from ..core.screen_parser import format_screen
from ..runtime import get_runtime, tool_wrapper


@tool_wrapper("connect", requires_session=False)
def connect() -> str:
    """Open a TN3270 connection to the configured host. Idempotent.

    Does NOT log in; call `login(userid)` afterwards.
    """
    rt = get_runtime()
    msg = rt.session.connect()
    raw = rt.session.get_raw_screen()
    return f"{msg}\n\n{format_screen(raw)}"


@tool_wrapper("login", requires_session=False, arg_keys=("userid",))
def login(userid: str) -> str:
    """Log in to TSO as `userid`. Password is fetched from the OS keychain.

    Set the password once via `scripts/set_password.py` before calling this.

    Args:
        userid: RACF userid.
    """
    if not userid:
        return "REFUSED: userid required"
    rt = get_runtime()
    msg = rt.session.login(userid)
    rt.audit.set_userid(userid)
    raw = rt.session.get_raw_screen()
    return f"{msg}\n\n{format_screen(raw)}"


@tool_wrapper("disconnect", requires_session=False)
def disconnect() -> str:
    """Close the TN3270 session cleanly."""
    rt = get_runtime()
    return rt.session.disconnect()


@tool_wrapper("status", requires_session=False)
def status() -> str:
    """Return a one-line status: host, connected flag, userid, mode."""
    rt = get_runtime()
    return rt.session.status_summary()


@tool_wrapper("force_cleanup", requires_session=False)
def force_cleanup() -> str:
    """Force-reset the host-side session for the configured userid.

    Use when a prior dirty disconnect (or external session) is holding the
    userid as "IN USE" and blocking new logons. Steps:

      1. Drive the current TN3270 session through the robust logoff
         protocol (navigate to READY then LOGOFF).
      2. If still dirty, surface a one-line operator instruction for
         the Hercules console MODIFY command which always works:
         ``/F TSO,USER=<userid>,LOGOFF``.

    Returns a single-line status that the AI can echo verbatim.
    """
    rt = get_runtime()
    userid = rt.session.userid or rt.cfg.userid or "<userid>"
    result = rt.session.disconnect()
    if "(clean)" in result:
        return f"OK: {userid} cleanly logged off on host."
    return (
        f"WARNING: dirty disconnect ({result}). "
        f"If new logons still fail with IKJ56425I IN USE, "
        f"run on the Hercules console:\n"
        f"  /F TSO,USER={userid},LOGOFF"
    )


@tool_wrapper("reconnect", requires_session=False)
def reconnect() -> str:
    """Force a disconnect + reconnect. Re-logs in if a userid was previously set."""
    rt = get_runtime()
    rt.session.disconnect()
    rt.session.connect()
    if rt.session.userid:
        rt.session.login(rt.session.userid)
    return f"reconnected\n\n{format_screen(rt.session.get_raw_screen())}"
