from __future__ import annotations

from pathlib import Path

from mainframe_mcp.config import load_config


def test_defaults_when_no_yaml():
    cfg = load_config()
    assert cfg.mainframe.port == 23
    assert cfg.safety.default_mode == "READ"
    assert cfg.rate_limits.calls_per_minute == 60


def test_yaml_overrides(tmp_path: Path):
    p = tmp_path / "config.yaml"
    p.write_text(
        "mainframe:\n"
        "  host: example.com\n"
        "  port: 992\n"
        "  tls: true\n"
        "scope:\n"
        "  allowed_datasets: ['FOO.*']\n",
        encoding="utf-8",
    )
    cfg = load_config(str(p))
    assert cfg.mainframe.host == "example.com"
    assert cfg.mainframe.port == 992
    assert cfg.mainframe.tls is True
    assert cfg.scope.allowed_datasets == ["FOO.*"]


def test_env_overrides_yaml(tmp_path: Path, monkeypatch):
    p = tmp_path / "config.yaml"
    p.write_text("mainframe:\n  host: ignored\n", encoding="utf-8")
    monkeypatch.setenv("MAINFRAME_HOST", "from-env")
    monkeypatch.setenv("MAINFRAME_USERID", "BOB")
    monkeypatch.setenv("MAINFRAME_MODE", "write")
    cfg = load_config(str(p))
    assert cfg.mainframe.host == "from-env"
    assert cfg.userid == "BOB"
    assert cfg.mode == "WRITE"
