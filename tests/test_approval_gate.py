"""Tests for orchestrator/approval_gate.py."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from orchestrator.approval_gate import ApprovalGate


@pytest.fixture
def gate():
    mock_wa = MagicMock()
    mock_wa.send_message = AsyncMock()
    g = ApprovalGate(whatsapp_client=mock_wa)
    return g


@pytest.mark.asyncio
async def test_approval_resolves_true(gate):
    async def approve_after_delay():
        await asyncio.sleep(0.05)
        # Find the token that was registered
        token = next(iter(gate._pending))
        gate.resolve_approval(token, True)

    task = asyncio.create_task(approve_after_delay())
    result = await gate.request_approval("feature", "write_file", {"path": "x.py"}, "sess1")
    await task
    assert result is True


@pytest.mark.asyncio
async def test_denial_resolves_false(gate):
    async def deny_after_delay():
        await asyncio.sleep(0.05)
        token = next(iter(gate._pending))
        gate.resolve_approval(token, False)

    task = asyncio.create_task(deny_after_delay())
    result = await gate.request_approval("feature", "git_push", {"branch": "main"}, "sess1")
    await task
    assert result is False


@pytest.mark.asyncio
async def test_timeout_returns_false(monkeypatch):
    import orchestrator.approval_gate as ag_module

    monkeypatch.setattr(ag_module, "APPROVAL_TIMEOUT", 0)
    mock_wa = MagicMock()
    mock_wa.send_message = AsyncMock()
    gate = ApprovalGate(whatsapp_client=mock_wa)
    result = await gate.request_approval("devops", "aws_deploy", {}, "sess")
    assert result is False


def test_resolve_unknown_token_does_not_raise(gate):
    gate.resolve_approval("UNKNOWN1", True)  # should not raise
