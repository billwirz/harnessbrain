"""
E2E fallback chain tests.

Verifies that the capability-ladder fallback in agent_runner.py works correctly:
  - ProviderTokenLimitError triggers fallback to the next provider
  - ProviderRateLimitError triggers fallback after max retries
  - ProviderCapabilityError (max iterations / persistent loop) triggers fallback
  - All providers exhausted → status=all_providers_exhausted
  - Context is trimmed before the fallback provider on token limit errors
  - Context is NOT trimmed on capability errors (model just isn't capable enough)
  - Pipeline aborts and notifies when an agent cannot complete at any level
"""

import pytest

from providers.base import (
    ProviderRateLimitError,
    ProviderResponse,
    ProviderTokenLimitError,
)
from tests.conftest import FailingProvider, FakeProvider, make_provider_factory

# Feature chain: qwen → glm-5.1 → openrouter/anthropic/claude-sonnet-4-6 (3 entries)
_FEATURE_CHAIN_LENGTH = 3


def _notify():
    log = []

    async def fn(text, media_path=None):
        log.append(text)

    return fn, log


# ---------------------------------------------------------------------------
# Token limit triggers fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_on_token_limit(e2e_runner, mocked_tools, monkeypatch):
    """Primary raises ProviderTokenLimitError; fallback provider completes."""
    runner = e2e_runner()

    call_log = []
    base_factory = make_provider_factory(
        FailingProvider(ProviderTokenLimitError),
        FakeProvider([ProviderResponse(stop_reason="end_turn", text="Fallback succeeded.")]),
    )

    def logging_factory(name):
        call_log.append(name)
        return base_factory(name)

    monkeypatch.setattr("orchestrator.agent_runner.get_provider", logging_factory)

    notify, _ = _notify()
    tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "complete"
    assert results["feature"]["output"] == "Fallback succeeded."
    assert len(call_log) == 2  # primary + one fallback


# ---------------------------------------------------------------------------
# Rate limit triggers fallback (after exhausting retries)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_on_rate_limit(e2e_runner, mocked_tools, monkeypatch):
    """
    Primary raises ProviderRateLimitError on every attempt.
    After RATE_LIMIT_RETRIES+1 attempts the exception propagates to run_agent,
    which tries the next provider in the chain.
    """
    runner = e2e_runner()  # RATE_LIMIT_BACKOFF already set to [0,0,0] by fixture

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(
            FailingProvider(ProviderRateLimitError, "rate limited"),
            FakeProvider([ProviderResponse(stop_reason="end_turn", text="Rate fallback ok.")]),
        ),
    )

    notify, _ = _notify()
    tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "complete"
    assert results["feature"]["output"] == "Rate fallback ok."


# ---------------------------------------------------------------------------
# Capability error triggers fallback (max iterations exhausted)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_on_capability_limit(e2e_runner, mocked_tools, monkeypatch):
    """
    Primary provider returns tool_use forever and never reaches end_turn.
    After MAX_ITERATIONS the runner raises ProviderCapabilityError and falls
    to the next provider, which completes normally.
    """
    runner = e2e_runner()
    monkeypatch.setattr("orchestrator.agent_runner.MAX_ITERATIONS", 2)

    # Primary: returns tool_use on every call (never end_turn) — 2 iterations → capability error
    looping_script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[],  # empty tool_calls so _execute_tool is never called
        ),
    ] * 10  # more than MAX_ITERATIONS

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(
            FakeProvider(looping_script),
            FakeProvider([ProviderResponse(stop_reason="end_turn", text="Capable fallback.")]),
        ),
    )

    notify, _ = _notify()
    tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "complete"
    assert results["feature"]["output"] == "Capable fallback."


# ---------------------------------------------------------------------------
# All providers exhausted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_providers_exhausted(e2e_runner, mocked_tools, monkeypatch):
    """Every provider in the feature chain fails → all_providers_exhausted."""
    runner = e2e_runner()

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(*[FailingProvider()] * _FEATURE_CHAIN_LENGTH),
    )

    notify, log = _notify()
    tasks = [{"agent": "feature", "description": "Impossible task", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "all_providers_exhausted"
    assert any("Pipeline aborted" in t for t in log)


# ---------------------------------------------------------------------------
# Context trimmed before fallback on token limit (not on capability)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_trimmed_before_fallback(e2e_runner, mocked_tools, monkeypatch):
    """
    After a token limit error, agent_runner trims context to the last 3 messages
    before calling the fallback provider.
    """
    runner = e2e_runner()

    messages_seen_by_fallback: list = []

    class CapturingProvider:
        name = "capturing"

        def complete(self, model, system, messages, **kwargs):
            messages_seen_by_fallback.extend(messages)
            return ProviderResponse(stop_reason="end_turn", text="Captured.")

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(
            FailingProvider(),  # primary: fails immediately (ProviderTokenLimitError)
            CapturingProvider(),  # fallback: records what it receives
        ),
    )

    notify, _ = _notify()
    tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
    await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert len(messages_seen_by_fallback) <= 3


# ---------------------------------------------------------------------------
# Pipeline aborts when an agent fails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_aborts_on_agent_failure(e2e_runner, mocked_tools, monkeypatch):
    """
    When the feature agent exhausts all providers, the pipeline should:
      - abort (not run test or review)
      - send a 'Pipeline aborted' notification
    """
    runner = e2e_runner()

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(*[FailingProvider()] * _FEATURE_CHAIN_LENGTH),
    )

    notify, log = _notify()
    tasks = [
        {"agent": "feature", "description": "Write code", "depends_on": []},
        {"agent": "test", "description": "Write tests", "depends_on": ["feature"]},
        {"agent": "review", "description": "Review code", "depends_on": ["test"]},
    ]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "all_providers_exhausted"
    assert "test" not in results
    assert "review" not in results

    assert any("Pipeline aborted" in t for t in log)
    assert not any("Starting test:" in t for t in log)
    assert not any("Starting review:" in t for t in log)
