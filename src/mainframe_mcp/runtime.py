"""Shared runtime singletons used by every tool module."""
from __future__ import annotations

import atexit
import functools
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

from pathlib import Path

from .audit import AuditLog
from .config import Config, load_config
from .core.baselines import BaselineStore, FrameAction
from .core.exceptions import (
    AbendLockout,
    LoginError,
    MainframeError,
    PermissionDenied,
    RateLimitExceeded,
    RequiresConfirmation,
    ScreenTimeout,
    SessionError,
)
from .core.dataset_transport import DatasetDispatcher
from .core.ftp_client import MainframeFTP
from .core.git_helper import GitHelper
from .core.job_runner import JobRunner
from .core.session import MainframeSession
from .safety.abend_state import AbendLockoutState
from .safety.tokens import TokenStore
from .safety.rate_limiter import TokenBucket

logger = logging.getLogger("mainframe_mcp.runtime")

F = TypeVar("F", bound=Callable[..., str])


@dataclass(slots=True)
class Runtime:
    cfg: Config
    session: MainframeSession
    ftp: MainframeFTP
    datasets: DatasetDispatcher
    audit: AuditLog
    rate_limiter: TokenBucket
    abend_state: AbendLockoutState
    git: GitHelper
    tokens: TokenStore
    jobs: JobRunner
    baselines: BaselineStore
    # Last 3270 action (AID key or typed text) issued by any nav/session
    # tool. Phase 5 capture_baseline reads this to pair each recorded
    # screen with the action that produced it.
    last_action: FrameAction = field(default_factory=FrameAction.none)


_runtime: Runtime | None = None


def get_runtime() -> Runtime:
    global _runtime
    if _runtime is None:
        cfg = load_config()
        session = MainframeSession(cfg)
        ftp = MainframeFTP(cfg)
        datasets = DatasetDispatcher(cfg, session, ftp)
        audit = AuditLog(cfg.safety.audit_log_path, cfg.userid)
        bucket = TokenBucket(cfg.rate_limits.calls_per_minute, cfg.rate_limits.burst)
        lockout = AbendLockoutState(cfg.safety.abend_lockout_calls)
        git = GitHelper(cfg)
        tokens = TokenStore(ttl_seconds=cfg.safety.require_confirmation_token_minutes * 60)
        jobs = JobRunner(session, cfg, datasets._ispf)  # share the ispf adapter for TSO READY drive
        # Baselines live under tests/baselines/ per README §8. Use the
        # workspace root as a stable anchor when MAINFRAME_CONFIG points
        # somewhere unusual.
        baselines = BaselineStore(Path("./tests/baselines"))
        _runtime = Runtime(
            cfg=cfg,
            session=session,
            ftp=ftp,
            datasets=datasets,
            audit=audit,
            rate_limiter=bucket,
            abend_state=lockout,
            git=git,
            tokens=tokens,
            jobs=jobs,
            baselines=baselines,
        )
        atexit.register(_shutdown)
    return _runtime


def _shutdown() -> None:
    global _runtime
    if _runtime is None:
        return
    try:
        _runtime.session.disconnect()
    except Exception:
        pass
    try:
        _runtime.ftp.close()
    except Exception:
        pass
    try:
        _runtime.audit.close()
    except Exception:
        pass
    _runtime = None


def tool_wrapper(
    name: str,
    *,
    requires_session: bool = True,
    arg_keys: tuple[str, ...] | None = None,
) -> Callable[[F], F]:
    """Decorator: rate-limit, audit, abend lockout, exception normalization.

    Tools return strings prefixed with REFUSED:/ERROR:/CONFIRM: per spec.
    """

    def deco(fn: F) -> F:
        @functools.wraps(fn)
        def wrapped(*args: Any, **kwargs: Any) -> str:
            rt = get_runtime()
            call_args = {k: v for k, v in kwargs.items()}
            if arg_keys:
                for i, key in enumerate(arg_keys):
                    if i < len(args):
                        call_args[key] = args[i]
            row = rt.audit.log_call(name, call_args)

            try:
                rt.rate_limiter.acquire()
                locked, code = rt.abend_state.consume()
                if locked:
                    msg = (
                        f"abend lockout active ({code}); "
                        f"{rt.abend_state.remaining} call(s) remaining before resume"
                    )
                    rt.audit.log_outcome("refused", msg, row_id=row)
                    return f"REFUSED: {msg}"

                if requires_session:
                    rt.session.ensure_connected()

                result = fn(*args, **kwargs)
                if isinstance(result, str) and result.startswith(("REFUSED:", "ERROR:", "CONFIRM:")):
                    rt.audit.log_outcome(
                        "refused" if result.startswith("REFUSED:") else "error" if result.startswith("ERROR:") else "ok",
                        result.split(":", 1)[1].strip()[:200],
                        row_id=row,
                    )
                    return result

                # Abend detection is the explicit job of check_for_errors; do NOT
                # scan generic tool result strings here (they may contain the literal
                # word "ABEND" as part of an informational message).
                rt.audit.log_outcome("ok", None, row_id=row)
                return str(result)

            except PermissionDenied as e:
                rt.audit.log_outcome("refused", str(e), row_id=row)
                return f"REFUSED: {e}"
            except RequiresConfirmation as e:
                rt.audit.log_outcome("refused", str(e), row_id=row)
                return f"CONFIRM: {e}"
            except RateLimitExceeded as e:
                rt.audit.log_outcome("refused", str(e), row_id=row)
                return f"REFUSED: {e}"
            except AbendLockout as e:
                rt.audit.log_outcome("refused", str(e), row_id=row)
                return f"REFUSED: {e}"
            except LoginError as e:
                rt.audit.log_outcome("error", str(e), row_id=row)
                return f"ERROR: login failed: {e}"
            except ScreenTimeout as e:
                rt.audit.log_outcome("error", str(e), row_id=row)
                return f"ERROR: timeout: {e}"
            except SessionError as e:
                rt.audit.log_outcome("error", str(e), row_id=row)
                return f"ERROR: session: {e}"
            except MainframeError as e:
                rt.audit.log_outcome("error", str(e), row_id=row)
                return f"ERROR: {e}"
            except Exception as e:  # last resort
                logger.exception("%s failed", name)
                rt.audit.log_outcome("error", repr(e), row_id=row)
                return f"ERROR: {type(e).__name__}: {e}"

        return wrapped  # type: ignore[return-value]

    return deco
