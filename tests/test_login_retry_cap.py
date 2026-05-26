from __future__ import annotations

import pytest

from mainframe_mcp.config import Config
from mainframe_mcp.core.exceptions import LoginError
from mainframe_mcp.core.session import MainframeSession


def test_max_password_failures_constant_is_two():
    """Hard cap stops short of the typical RACF 3-strike revoke."""
    assert MainframeSession.MAX_PASSWORD_FAILURES == 2


def test_login_refuses_when_counter_at_cap():
    sess = MainframeSession(Config())
    sess._password_failures["ADCDA"] = MainframeSession.MAX_PASSWORD_FAILURES
    with pytest.raises(LoginError, match="refusing to retry"):
        sess.login("ADCDA")


def test_login_refuses_when_counter_above_cap():
    sess = MainframeSession(Config())
    sess._password_failures["ADCDA"] = MainframeSession.MAX_PASSWORD_FAILURES + 5
    with pytest.raises(LoginError, match="refusing to retry"):
        sess.login("ADCDA")


def test_login_allowed_when_counter_below_cap_for_different_userid():
    """Failure counter is per-userid; ADCDA failing doesn't block IBMUSER."""
    sess = MainframeSession(Config())
    sess._password_failures["ADCDA"] = MainframeSession.MAX_PASSWORD_FAILURES
    # IBMUSER has no recorded failures: the cap guard should not fire for it.
    # Anything else may fail (no keyring, no s3270, etc) and is acceptable —
    # we only care that the failure message is NOT the cap message.
    try:
        sess.login("IBMUSER")
    except Exception as exc:
        assert "refusing to retry" not in str(exc)


def test_login_refuses_with_specific_cap_in_message():
    sess = MainframeSession(Config())
    sess._password_failures["ADCDA"] = MainframeSession.MAX_PASSWORD_FAILURES
    with pytest.raises(LoginError, match=r"cap=2"):
        sess.login("ADCDA")
