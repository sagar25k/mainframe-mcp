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


@tool_wrapper("reconnect", requires_session=False)
def reconnect() -> str:
    """Force a disconnect + reconnect. Re-logs in if a userid was previously set."""
    rt = get_runtime()
    rt.session.disconnect()
    rt.session.connect()
    if rt.session.userid:
        rt.session.login(rt.session.userid)
    return f"reconnected\n\n{format_screen(rt.session.get_raw_screen())}"
