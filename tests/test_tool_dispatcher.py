"""
tests/test_tool_dispatcher.py

Tests for the tool-call dispatcher (Feature 3):
  - _is_malformed_tool_call: detects empty inputs on tools that need params
  - _repair_tool_call_inputs: calls dispatcher model to fix malformed calls
  - Integration: malformed calls are repaired before execution in the agentic loop
"""

import pytest

from orchestrator.agent_runner import _is_malformed_tool_call, _tool_needs_params
from providers.base import ProviderResponse, ToolUseBlock

# ---------------------------------------------------------------------------
# Minimal tool schemas for testing
# ---------------------------------------------------------------------------

TOOL_SCHEMAS = [
    {
        "name": "read_file",
        "description": "Read a file",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "git_status",
        "description": "Get git status",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "run_shell",
        "description": "Run a shell command",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
]


# ---------------------------------------------------------------------------
# _tool_needs_params
# ---------------------------------------------------------------------------


def test_tool_needs_params_with_properties():
    assert _tool_needs_params("read_file", TOOL_SCHEMAS) is True


def test_tool_needs_params_no_properties():
    assert _tool_needs_params("git_status", TOOL_SCHEMAS) is False


def test_tool_needs_params_unknown_tool():
    assert _tool_needs_params("unknown_tool", TOOL_SCHEMAS) is False


# ---------------------------------------------------------------------------
# _is_malformed_tool_call
# ---------------------------------------------------------------------------


def test_is_malformed_empty_input_on_parameterised_tool():
    tc = ToolUseBlock(id="tc1", name="read_file", input={})
    assert _is_malformed_tool_call(tc, TOOL_SCHEMAS) is True


def test_is_not_malformed_when_input_provided():
    tc = ToolUseBlock(id="tc1", name="read_file", input={"path": "/foo.py"})
    assert _is_malformed_tool_call(tc, TOOL_SCHEMAS) is False


def test_is_not_malformed_for_parameterless_tool():
    tc = ToolUseBlock(id="tc1", name="git_status", input={})
    assert _is_malformed_tool_call(tc, TOOL_SCHEMAS) is False


def test_is_malformed_none_input_treated_as_empty():
    # ToolUseBlock.input is typed as dict but some providers may produce None
    tc = ToolUseBlock(id="tc1", name="run_shell", input=None)
    # None is falsy so _is_malformed_tool_call should treat it as empty
    assert _is_malformed_tool_call(tc, TOOL_SCHEMAS) is True


# ---------------------------------------------------------------------------
# _repair_tool_call_inputs
# ---------------------------------------------------------------------------


def _make_runner(e2e_runner, monkeypatch, dispatcher_response: str):
    """Build an AgentRunner whose dispatcher chain returns dispatcher_response."""
    runner = e2e_runner()

    from tests.conftest import FakeProvider

    dispatch_provider = FakeProvider(
        [ProviderResponse(stop_reason="end_turn", text=dispatcher_response, tool_calls=[])]
    )
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        lambda name: dispatch_provider,
    )
    return runner


@pytest.mark.asyncio
async def test_repair_returns_corrected_inputs(e2e_runner, monkeypatch, mocked_tools):
    """Dispatcher JSON is parsed and returned as a new ToolUseBlock."""
    runner = _make_runner(
        e2e_runner,
        monkeypatch,
        '{"path": "orchestrator/agent_runner.py"}',
    )

    from orchestrator.context_manager import AgentContext

    ctx = AgentContext(
        session_id="s",
        agent_name="feature",
        messages=[
            {"role": "user", "content": "Read the agent runner file"},
        ],
    )

    tc = ToolUseBlock(id="tc1", name="read_file", input={})
    repaired = await runner._repair_tool_call_inputs(tc, ctx, TOOL_SCHEMAS)

    assert repaired.name == "read_file"
    assert repaired.id == "tc1"
    assert repaired.input == {"path": "orchestrator/agent_runner.py"}


@pytest.mark.asyncio
async def test_repair_strips_markdown_fences(e2e_runner, monkeypatch, mocked_tools):
    """Dispatcher may wrap JSON in ```json fences — these should be stripped."""
    runner = _make_runner(
        e2e_runner,
        monkeypatch,
        '```json\n{"command": "pytest tests/ -q"}\n```',
    )

    from orchestrator.context_manager import AgentContext

    ctx = AgentContext(
        session_id="s",
        agent_name="feature",
        messages=[
            {"role": "user", "content": "Run tests"},
        ],
    )

    tc = ToolUseBlock(id="tc2", name="run_shell", input={})
    repaired = await runner._repair_tool_call_inputs(tc, ctx, TOOL_SCHEMAS)

    assert repaired.input == {"command": "pytest tests/ -q"}


@pytest.mark.asyncio
async def test_repair_returns_original_on_bad_json(e2e_runner, monkeypatch, mocked_tools):
    """If dispatcher returns unparseable output, original tc is returned (never raises)."""
    runner = _make_runner(e2e_runner, monkeypatch, "I cannot determine the path.")

    from orchestrator.context_manager import AgentContext

    ctx = AgentContext(
        session_id="s", agent_name="feature", messages=[{"role": "user", "content": "something"}]
    )

    tc = ToolUseBlock(id="tc3", name="read_file", input={})
    repaired = await runner._repair_tool_call_inputs(tc, ctx, TOOL_SCHEMAS)

    # Falls back to original
    assert repaired is tc


@pytest.mark.asyncio
async def test_repair_returns_original_on_provider_failure(e2e_runner, monkeypatch, mocked_tools):
    """If all dispatcher providers fail, original tc is returned (never raises)."""
    from providers.base import ProviderCapabilityError
    from tests.conftest import FailingProvider

    runner = e2e_runner()
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        lambda name: FailingProvider(ProviderCapabilityError),
    )

    from orchestrator.context_manager import AgentContext

    ctx = AgentContext(
        session_id="s", agent_name="feature", messages=[{"role": "user", "content": "something"}]
    )

    tc = ToolUseBlock(id="tc4", name="read_file", input={})
    repaired = await runner._repair_tool_call_inputs(tc, ctx, TOOL_SCHEMAS)
    assert repaired is tc


# ---------------------------------------------------------------------------
# Integration: malformed calls repaired in the agentic loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agentic_loop_repairs_malformed_tool_call(e2e_runner, monkeypatch, mocked_tools):
    """
    When the main model emits a tool_use with empty inputs, the dispatcher
    provides correct inputs, and the tool executes successfully instead of
    returning an error that causes the model to loop.
    """
    from tests.conftest import FakeProvider

    read_calls = []

    async def fake_read_file(path, **_):
        read_calls.append(path)
        return {"content": f"# content of {path}"}

    from tools import TOOL_REGISTRY

    monkeypatch.setitem(TOOL_REGISTRY, "read_file", fake_read_file)

    # Main model: emits malformed read_file call, then end_turn
    # Dispatcher: returns corrected path
    call_count = [0]

    def provider_factory(name):
        call_count[0] += 1
        if call_count[0] == 1:
            # Main model — first call: malformed tool_use
            return FakeProvider(
                [
                    ProviderResponse(
                        stop_reason="tool_use",
                        text="",
                        tool_calls=[ToolUseBlock(id="tc-loop-1", name="read_file", input={})],
                    ),
                    ProviderResponse(stop_reason="end_turn", text="Done reading."),
                ]
            )
        # Dispatcher — repairs to correct path
        return FakeProvider(
            [
                ProviderResponse(
                    stop_reason="end_turn",
                    text='{"path": "README.md"}',
                    tool_calls=[],
                ),
            ]
        )

    monkeypatch.setattr("orchestrator.agent_runner.get_provider", provider_factory)

    runner = e2e_runner()
    msgs = []

    async def notify_fn(text, media_path=None):
        msgs.append(text)

    tasks = [{"agent": "feature", "description": "Read the README", "depends_on": []}]
    results = await runner.execute_task_list(
        tasks=tasks, session_id="dispatch-integ", notify_fn=notify_fn
    )

    # Feature agent completed successfully
    assert results["feature"]["status"] == "complete"
    # The repaired path was used for the read
    assert "README.md" in read_calls, f"Expected README.md in {read_calls}"
