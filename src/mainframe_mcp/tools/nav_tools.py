"""Navigation tools: AID keys + text entry + waits."""
from __future__ import annotations

from ..core.baselines import FrameAction
from ..core.screen_parser import format_screen
from ..runtime import get_runtime, tool_wrapper


def _screen_after() -> str:
    rt = get_runtime()
    raw = rt.session.get_raw_screen()
    return format_screen(raw)


def _record_aid(aid: str) -> None:
    """Pin the latest AID key to runtime.last_action for Phase 5 capture."""
    get_runtime().last_action = FrameAction(kind="aid", value=aid)


def _record_text(text: str) -> None:
    get_runtime().last_action = FrameAction(kind="text", value=text)


@tool_wrapper("send_enter")
def send_enter() -> str:
    """Send the ENTER AID key. Returns the resulting screen."""
    rt = get_runtime()
    rt.session.send_aid("ENTER")
    _record_aid("ENTER")
    return _screen_after()


@tool_wrapper("send_pf", arg_keys=("number",))
def send_pf(number: int) -> str:
    """Send a PF key (1-24). Returns the resulting screen.

    Args:
        number: PF key number (1-24).
    """
    if not 1 <= number <= 24:
        return f"REFUSED: PF number must be 1-24, got {number}"
    rt = get_runtime()
    rt.session.send_aid(f"PF{number}")
    _record_aid(f"PF{number}")
    return _screen_after()


@tool_wrapper("send_pa", arg_keys=("number",))
def send_pa(number: int) -> str:
    """Send a PA key (1-3). Returns the resulting screen.

    Args:
        number: PA key number (1-3).
    """
    if not 1 <= number <= 3:
        return f"REFUSED: PA number must be 1-3, got {number}"
    rt = get_runtime()
    rt.session.send_aid(f"PA{number}")
    _record_aid(f"PA{number}")
    return _screen_after()


@tool_wrapper("send_clear")
def send_clear() -> str:
    """Send the CLEAR AID key. Returns the resulting screen."""
    rt = get_runtime()
    rt.session.send_aid("CLEAR")
    _record_aid("CLEAR")
    return _screen_after()


@tool_wrapper("send_keys", arg_keys=("text",))
def send_keys(text: str) -> str:
    """Type text into the current input field at the cursor position. Does NOT submit.

    Use send_enter / send_pf afterwards to submit. Do NOT use for passwords; the login
    tool fetches them from the OS keychain.

    Args:
        text: Characters to type.
    """
    if not text:
        return "REFUSED: empty text"
    rt = get_runtime()
    rt.session.send_text(text)
    _record_text(text)
    return _screen_after()


@tool_wrapper("wait_for_text", arg_keys=("pattern", "timeout"))
def wait_for_text(pattern: str, timeout: float = 10.0) -> str:
    """Block until `pattern` appears anywhere on screen or timeout elapses.

    Args:
        pattern: Literal text to wait for (case-insensitive).
        timeout: Seconds to wait. Default 10.
    """
    rt = get_runtime()
    ok = rt.session.wait_for_text(pattern, timeout=timeout)
    if not ok:
        return f"TIMEOUT after {timeout}s waiting for {pattern!r}\n\n" + _screen_after()
    return f"matched {pattern!r}\n\n" + _screen_after()


@tool_wrapper("wait_for_screen_change", arg_keys=("timeout",))
def wait_for_screen_change(timeout: float = 10.0) -> str:
    """Block until the screen changes from its last observed state, or timeout elapses.

    Args:
        timeout: Seconds to wait. Default 10.
    """
    rt = get_runtime()
    ok = rt.session.wait_for_change(timeout=timeout)
    if not ok:
        return f"TIMEOUT after {timeout}s; screen unchanged\n\n" + _screen_after()
    return "screen changed\n\n" + _screen_after()
