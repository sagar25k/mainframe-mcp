"""Shared pytest fixtures."""
from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    """Run each test in a clean temp dir with no inherited mainframe env vars."""
    monkeypatch.chdir(tmp_path)
    for var in ("MAINFRAME_HOST", "MAINFRAME_USERID", "MAINFRAME_MODE", "MAINFRAME_CONFIG", "MAINFRAME_DEBUG"):
        monkeypatch.delenv(var, raising=False)
    # ensure the runtime singleton is reset between tests
    import mainframe_mcp.runtime as rt
    rt._runtime = None
    yield


@pytest.fixture
def screens_dir() -> Path:
    return Path(__file__).parent / "fixtures" / "screens"
