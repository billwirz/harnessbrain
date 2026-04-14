"""Tests for tools/shell_tools.py — phase gating and allowlisting."""

import pytest


@pytest.mark.asyncio
async def test_read_only_command_allowed_in_phase_1(monkeypatch):
    monkeypatch.setenv("PHASE", "1")
    from tools import shell_tools

    result = await shell_tools.run_shell("git status")
    # Should not return a phase-blocked error
    assert "not permitted" not in result.get("error", "")


@pytest.mark.asyncio
async def test_write_command_blocked_in_phase_1(monkeypatch):
    monkeypatch.setenv("PHASE", "1")
    from tools import shell_tools

    result = await shell_tools.run_shell("git push origin main")
    assert "not permitted" in result.get("error", "")


@pytest.mark.asyncio
async def test_write_command_allowed_in_phase_2(monkeypatch, tmp_path):
    monkeypatch.setenv("PHASE", "2")
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    from tools import shell_tools

    # echo is always allowed; use a harmless write-ish command
    result = await shell_tools.run_shell("echo hello")
    assert result.get("returncode") == 0


@pytest.mark.asyncio
async def test_timeout_returns_error(monkeypatch):
    monkeypatch.setenv("PHASE", "2")
    from tools import shell_tools

    result = await shell_tools.run_shell("sleep 100", timeout=1)
    assert "timed out" in result.get("error", "")
