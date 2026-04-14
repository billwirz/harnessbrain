"""
tests/test_architect.py

Unit tests for the architect pre-planning agent.

Covers:
  - _run_architect returns None when ARCHITECT_ENABLED=0
  - _run_architect returns None when no feature tasks exist
  - _run_architect injects plan text into feature task descriptions
  - _run_architect returns None when architect output has no IMPLEMENTATION PLAN block
  - _run_architect returns None on agent failure (never raises)
  - execute_task_list injects architect plan into feature task description
"""

import pytest

from providers.base import ProviderResponse

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _notify():
    msgs = []

    async def notify(text, media_path=None):
        msgs.append(text)

    return notify, msgs


def _arch_response(plan_text: str) -> ProviderResponse:
    return ProviderResponse(stop_reason="end_turn", text=plan_text, tool_calls=[])


GOOD_PLAN = """IMPLEMENTATION PLAN

TASK SUMMARY:
Add a greet() function to utils.py.

FILES:
- utils.py: modify — add greet(name: str) -> str

APPROACH:
- Add the function after existing imports
- Follow existing docstring style

PITFALLS:
- File does not exist yet; create it
"""

BAD_PLAN = "Sure, I'll help with that! No structured plan here."


# ---------------------------------------------------------------------------
# Tests: _run_architect in isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_architect_disabled_by_env(e2e_runner, monkeypatch):
    """ARCHITECT_ENABLED=0 skips the architect immediately."""
    monkeypatch.setenv("ARCHITECT_ENABLED", "0")
    runner = e2e_runner()
    notify, msgs = _notify()
    tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
    result = await runner._run_architect(tasks=tasks, session_id="test-arch-1", notify_fn=notify)
    assert result is None
    # No notifications should have been sent
    assert not any("architect" in m.lower() for m in msgs)


@pytest.mark.asyncio
async def test_architect_skipped_when_no_feature_task(e2e_runner, monkeypatch):
    """If the task list has no feature task, architect is skipped."""
    monkeypatch.setenv("ARCHITECT_ENABLED", "1")
    runner = e2e_runner()
    notify, msgs = _notify()
    tasks = [{"agent": "review", "description": "Review it", "depends_on": []}]
    result = await runner._run_architect(tasks=tasks, session_id="test-arch-2", notify_fn=notify)
    assert result is None


@pytest.mark.asyncio
async def test_architect_returns_plan_on_success(e2e_runner, monkeypatch, mocked_tools):
    """When architect produces a valid plan, it is returned."""
    monkeypatch.setenv("ARCHITECT_ENABLED", "1")
    runner = e2e_runner()

    from tests.conftest import FakeProvider

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        lambda name: FakeProvider([_arch_response(GOOD_PLAN)]),
    )

    notify, msgs = _notify()
    tasks = [{"agent": "feature", "description": "Add greet()", "depends_on": []}]
    result = await runner._run_architect(tasks=tasks, session_id="test-arch-3", notify_fn=notify)

    assert result is not None
    assert "IMPLEMENTATION PLAN" in result
    assert "greet()" in result
    assert any("architect done" in m for m in msgs)


@pytest.mark.asyncio
async def test_architect_returns_none_on_bad_plan(e2e_runner, monkeypatch, mocked_tools):
    """When architect output has no IMPLEMENTATION PLAN block, returns None."""
    monkeypatch.setenv("ARCHITECT_ENABLED", "1")
    runner = e2e_runner()

    from tests.conftest import FakeProvider

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        lambda name: FakeProvider([_arch_response(BAD_PLAN)]),
    )

    notify, _ = _notify()
    tasks = [{"agent": "feature", "description": "Add greet()", "depends_on": []}]
    result = await runner._run_architect(tasks=tasks, session_id="test-arch-4", notify_fn=notify)
    assert result is None


@pytest.mark.asyncio
async def test_architect_returns_none_on_failure(e2e_runner, monkeypatch, mocked_tools):
    """When architect agent fails (all providers exhausted), returns None — never raises."""
    monkeypatch.setenv("ARCHITECT_ENABLED", "1")
    runner = e2e_runner()

    from providers.base import ProviderCapabilityError
    from tests.conftest import FailingProvider

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        lambda name: FailingProvider(ProviderCapabilityError),
    )

    notify, _ = _notify()
    tasks = [{"agent": "feature", "description": "Add greet()", "depends_on": []}]
    # Should not raise even though all providers fail
    result = await runner._run_architect(tasks=tasks, session_id="test-arch-5", notify_fn=notify)
    assert result is None


# ---------------------------------------------------------------------------
# Tests: plan injection in execute_task_list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_architect_plan_injected_into_feature_task(e2e_runner, monkeypatch, mocked_tools):
    """
    When architect succeeds, its plan is prepended to the feature task description
    that the feature agent actually receives.
    """
    monkeypatch.setenv("ARCHITECT_ENABLED", "1")
    runner = e2e_runner()

    received_descriptions = []

    from tests.conftest import FakeProvider

    # Track what the feature agent actually received
    original_run_agent = runner.run_agent

    async def tracking_run_agent(agent_name, agent_config, task, session_id, chain_override=None):
        received_descriptions.append((agent_name, task["description"]))
        # Return a minimal successful result for non-architect agents
        if agent_name != "architect":
            return {
                "status": "complete",
                "output": "Done.",
                "artifacts": [],
                "tool_calls_log": [],
                "provider_used": "fake",
                "model_used": "fake/model",
                "iterations": 1,
            }
        return await original_run_agent(
            agent_name=agent_name,
            agent_config=agent_config,
            task=task,
            session_id=session_id,
            chain_override=chain_override,
        )

    runner.run_agent = tracking_run_agent

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        lambda name: FakeProvider([_arch_response(GOOD_PLAN)]),
    )

    notify, _ = _notify()
    tasks = [
        {"agent": "feature", "description": "Add greet() to utils.py", "depends_on": []},
        {"agent": "test", "description": "Write tests for greet()", "depends_on": ["feature"]},
        {"agent": "review", "description": "Review greet() impl", "depends_on": ["test"]},
    ]
    await runner.execute_task_list(tasks=tasks, session_id="test-inject-1", notify_fn=notify)

    feature_calls = [(name, desc) for name, desc in received_descriptions if name == "feature"]
    assert feature_calls, "Feature agent was not called"
    _, feature_desc = feature_calls[0]
    # Plan should be prepended
    assert "IMPLEMENTATION PLAN" in feature_desc
    assert "Add greet() to utils.py" in feature_desc
