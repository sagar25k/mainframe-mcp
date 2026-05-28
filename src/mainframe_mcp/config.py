"""Configuration loader: YAML file + env overrides + typed dataclasses."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(slots=True)
class MainframeCfg:
    host: str = "127.0.0.1"
    port: int = 23
    tls: bool = False
    model: str = "3279-2"
    code_page: str = "cp037"
    s3270_path: str = ""


@dataclass(slots=True)
class SessionCfg:
    # s3270 per-call wait timeout (seconds), passed to P3270Client as
    # timeoutInSec. Bounds a SINGLE wait primitive, not a whole phase.
    connect_timeout: int = 30
    keystroke_delay: float = 0.3
    screen_change_timeout: int = 10
    # Hard upper bound on the whole session-establish phase: TCP connect
    # + initial screen wait + stale-prompt scrub, up to the point login()
    # takes over. A wedged/slow s3270 or an un-settling banner can
    # otherwise loop here unbounded (the scrub + reconnect path sits
    # OUTSIDE the login budget). On overrun connect() tears the
    # subprocess down and raises ConnectTimeout.
    # Sized to fit the Hercules-banner bypass: initial field wait (~10s)
    # + up to BANNER_RECONNECT_MAX_ATTEMPTS (4) fresh reconnects, each
    # ~(clean close + connect + field wait ~10s). 90s leaves margin for
    # the flapping-host case while still being a hard backstop.
    connect_timeout_seconds: float = 90.0
    # s3270 per-call wait used as P3270Client timeoutInSec — bounds a
    # single waitForField. Kept short so "host accepted TCP but never
    # presented a 3270 field" (a VTAM/terminal-layer outage) fails in
    # ~field_wait_seconds instead of the old 30s, well inside the
    # establish ceiling.
    field_wait_seconds: float = 10.0
    # Hard bound on the graceful s3270 close (disconnect + endSession).
    # Those calls write to s3270 and block on a pipe read for the reply;
    # a wedged s3270 makes them hang forever, which would defeat the whole
    # bounded-session design. On overrun we force-kill the subprocess.
    teardown_timeout_seconds: float = 10.0
    # Hard upper bound on a full login() drive. A wedged or slow s3270
    # can otherwise block login indefinitely (each waitForField can wait
    # up to connect_timeout, and login loops many times). On exceeding
    # this budget login tears down the subprocess and raises LoginTimeout.
    login_timeout_seconds: float = 60.0
    # Per-step ceiling inside the login drive. If a single wait pushes
    # past the running login deadline, the drive aborts early with a
    # ScreenTimeout that captures the last screen so we can see WHERE it
    # wedged (logon panel / password prompt / post-logon banner).
    step_timeout_seconds: float = 10.0


@dataclass(slots=True)
class ScopeCfg:
    allowed_datasets: list[str] = field(default_factory=list)
    forbidden_patterns: list[str] = field(default_factory=list)
    read_only_patterns: list[str] = field(default_factory=list)
    suggest_only_patterns: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SafetyCfg:
    default_mode: str = "READ"
    require_confirmation_token_minutes: int = 5
    abend_lockout_calls: int = 5
    audit_log_path: str = "./logs/audit.sqlite"
    audit_retention_days: int = 30


@dataclass(slots=True)
class RateLimitCfg:
    calls_per_minute: int = 60
    burst: int = 10


@dataclass(slots=True)
class GitCfg:
    workspace_path: str = "./workspace"
    auto_commit: bool = True
    commit_author_name: str = "mainframe-mcp"
    commit_author_email: str = "noreply@local"


@dataclass(slots=True)
class LoggingCfg:
    level: str = "INFO"
    path: str = "./logs/mainframe-mcp.log"


@dataclass(slots=True)
class DatasetCfg:
    transport: str = "jcl"          # "jcl" | "ispf" | "ftp"
    fallback_to_ispf: bool = True   # when transport=ftp, auto-fallback if port unreachable
    ftp_reachability_timeout: float = 4.0
    max_scrape_pages: int = 200     # safety cap on F8 scroll iterations


@dataclass(slots=True)
class Config:
    mainframe: MainframeCfg = field(default_factory=MainframeCfg)
    session: SessionCfg = field(default_factory=SessionCfg)
    scope: ScopeCfg = field(default_factory=ScopeCfg)
    safety: SafetyCfg = field(default_factory=SafetyCfg)
    rate_limits: RateLimitCfg = field(default_factory=RateLimitCfg)
    git: GitCfg = field(default_factory=GitCfg)
    logging: LoggingCfg = field(default_factory=LoggingCfg)
    dataset: DatasetCfg = field(default_factory=DatasetCfg)
    userid: str = ""
    mode: str = "READ"
    debug: bool = False
    config_path: str = ""


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"config root must be mapping: {path}")
    return data


def _build_section(cls, data: dict[str, Any]):
    fields = {k: v for k, v in data.items() if hasattr(cls(), k)}
    return cls(**fields)


def load_config(path: str | None = None) -> Config:
    cfg_path = Path(path or os.environ.get("MAINFRAME_CONFIG") or "./config.yaml")
    data = _load_yaml(cfg_path)

    cfg = Config()
    cfg.config_path = str(cfg_path.resolve()) if cfg_path.is_file() else ""
    cfg.mainframe = _build_section(MainframeCfg, data.get("mainframe", {}))
    cfg.session = _build_section(SessionCfg, data.get("session", {}))
    cfg.scope = _build_section(ScopeCfg, data.get("scope", {}))
    cfg.safety = _build_section(SafetyCfg, data.get("safety", {}))
    cfg.rate_limits = _build_section(RateLimitCfg, data.get("rate_limits", {}))
    cfg.git = _build_section(GitCfg, data.get("git", {}))
    cfg.logging = _build_section(LoggingCfg, data.get("logging", {}))
    cfg.dataset = _build_section(DatasetCfg, data.get("dataset", {}))

    if host := os.environ.get("MAINFRAME_HOST"):
        cfg.mainframe.host = host
    cfg.userid = os.environ.get("MAINFRAME_USERID", "")
    cfg.mode = os.environ.get("MAINFRAME_MODE", cfg.safety.default_mode).upper()
    cfg.debug = os.environ.get("MAINFRAME_DEBUG", "0") == "1"
    if cfg.debug:
        cfg.logging.level = "DEBUG"
    return cfg
