"""
E2E pipeline tests.

Tests the full flow from execute_task_list() through the agentic loop to
tool execution and user notification, using mocked LLM providers and safe
tool fakes (no real file writes, no Playwright, no git mutations).

Scenarios covered:
  - Feature / test / review agents each run to completion
  - Full feature→test→review handoff in the correct order
  - Review agent screenshot is forwarded via notify_fn with media_path
  - Approval gate blocks tools, sends APPROVAL NEEDED via MockTelegramClient
  - Approval denial records the tool as denied and lets the agent continue
  - Phase gate skips devops in Phase 1
"""

import asyncio

import pytest

from providers.base import ProviderResponse, ToolUseBlock
from tests.conftest import (
    AutoApprovalGate,
    FakeProvider,
    make_provider_factory,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _notify_fn():
    """Returns (notify_fn, notifications_list).  notify_fn is a coroutine."""
    log = []

    async def notify(text, media_path=None):
        log.append({"text": text, "media_path": media_path})

    return notify, log


def _texts(log):
    return [n["text"] for n in log]


# ---------------------------------------------------------------------------
# Feature agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feature_agent_completes(e2e_runner, mocked_tools, monkeypatch):
    """Feature agent writes a file and returns end_turn."""
    runner = e2e_runner()
    script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc1",
                    name="write_file",
                    input={"path": "src/feature.py", "content": "def feature(): pass"},
                )
            ],
        ),
        ProviderResponse(stop_reason="end_turn", text="Feature implemented."),
    ]
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(FakeProvider(script)),
    )

    notify, log = _notify_fn()
    tasks = [{"agent": "feature", "description": "Add a feature function", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "complete"
    assert results["feature"]["output"] == "Feature implemented."
    assert mocked_tools["written"]["src/feature.py"] == "def feature(): pass"
    assert any("feature done" in t for t in _texts(log))


# ---------------------------------------------------------------------------
# Test agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_agent_completes(e2e_runner, mocked_tools, monkeypatch):
    """Test agent writes a test file and returns end_turn."""
    runner = e2e_runner()
    script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc1",
                    name="write_file",
                    input={"path": "tests/test_feature.py", "content": "def test_f(): assert True"},
                )
            ],
        ),
        ProviderResponse(stop_reason="end_turn", text="Tests written."),
    ]
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(FakeProvider(script)),
    )

    notify, log = _notify_fn()
    tasks = [{"agent": "test", "description": "Write tests for feature", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["test"]["status"] == "complete"
    assert "tests/test_feature.py" in mocked_tools["written"]
    assert any("test done" in t for t in _texts(log))


# ---------------------------------------------------------------------------
# Review agent — screenshot forwarded as artifact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_agent_screenshot_forwarded(e2e_runner, mocked_tools, monkeypatch):
    """
    Review agent calls git_diff (real, read-only), then take_screenshot (mocked),
    then returns VERDICT: PASS.  The screenshot path must be forwarded via
    notify_fn with media_path set.
    """
    runner = e2e_runner()
    script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[ToolUseBlock(id="tc1", name="git_diff", input={})],
        ),
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc2",
                    name="take_screenshot",
                    input={"url": "http://localhost:3000"},
                )
            ],
        ),
        ProviderResponse(stop_reason="end_turn", text="VERDICT: PASS\nCode looks good."),
    ]
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(FakeProvider(script)),
    )

    notify, log = _notify_fn()
    tasks = [{"agent": "review", "description": "Review the diff", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["review"]["status"] == "complete"
    assert "VERDICT: PASS" in results["review"]["output"]

    # Screenshot artifact was forwarded
    screenshot_notifs = [n for n in log if n["media_path"]]
    assert len(screenshot_notifs) == 1
    assert screenshot_notifs[0]["media_path"] in mocked_tools["screenshots"]
    assert "Screenshot attached:" in screenshot_notifs[0]["text"]


# ---------------------------------------------------------------------------
# Full pipeline handoff
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_pipeline_handoff(e2e_runner, mocked_tools, monkeypatch):
    """
    feature → test → review all complete.
    Notifications arrive in the correct order.
    """
    runner = e2e_runner()

    feature_script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc1",
                    name="write_file",
                    input={"path": "src/app.py", "content": "def app(): pass"},
                )
            ],
        ),
        ProviderResponse(stop_reason="end_turn", text="Feature complete."),
    ]
    test_script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc2",
                    name="write_file",
                    input={"path": "tests/test_app.py", "content": "def test_app(): assert True"},
                )
            ],
        ),
        ProviderResponse(stop_reason="end_turn", text="Tests complete."),
    ]
    review_script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc3",
                    name="take_screenshot",
                    input={"url": "http://localhost"},
                )
            ],
        ),
        ProviderResponse(stop_reason="end_turn", text="VERDICT: PASS"),
    ]

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(
            FakeProvider(feature_script),
            FakeProvider(test_script),
            FakeProvider(review_script),
        ),
    )

    notify, log = _notify_fn()
    tasks = [
        {"agent": "feature", "description": "Add app function", "depends_on": []},
        {"agent": "test", "description": "Write tests", "depends_on": ["feature"]},
        {"agent": "review", "description": "Review diff", "depends_on": ["test"]},
    ]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "complete"
    assert results["test"]["status"] == "complete"
    assert results["review"]["status"] == "complete"

    texts = _texts(log)
    # All three agents started and finished
    assert any("Starting feature:" in t for t in texts)
    assert any("feature done" in t for t in texts)
    assert any("Starting test:" in t for t in texts)
    assert any("test done" in t for t in texts)
    assert any("Starting review:" in t for t in texts)
    assert any("review done" in t for t in texts)

    # Ordering: feature must finish before test starts
    feat_done = next(i for i, t in enumerate(texts) if "feature done" in t)
    test_start = next(i for i, t in enumerate(texts) if "Starting test:" in t)
    test_done = next(i for i, t in enumerate(texts) if "test done" in t)
    review_start = next(i for i, t in enumerate(texts) if "Starting review:" in t)
    assert feat_done < test_start < test_done < review_start

    # Screenshot forwarded
    assert any(n["media_path"] for n in log)


# ---------------------------------------------------------------------------
# Approval gate — sends APPROVAL NEEDED via MockTelegramClient
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_request_sent_to_telegram(e2e_runner, mocked_tools, monkeypatch):
    """
    The real ApprovalGate sends 'APPROVAL NEEDED' via MockTelegramClient.
    A background task auto-resolves the approval so the test doesn't hang.
    Tool executes after approval.
    """
    from bridge.mock_telegram import MockTelegramClient
    from orchestrator.approval_gate import ApprovalGate

    client = MockTelegramClient()

    # Build runner then swap in a real gate backed by MockTelegramClient
    runner = e2e_runner()
    gate = ApprovalGate(whatsapp_client=client, state_store=runner.state)
    runner.gate = gate

    script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc1",
                    name="write_file",
                    input={"path": "src/out.py", "content": "x = 1"},
                )
            ],
        ),
        ProviderResponse(stop_reason="end_turn", text="Done."),
    ]
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(FakeProvider(script)),
    )

    # Background task: resolve approval as soon as the gate has a pending token
    async def auto_approve():
        for _ in range(200):
            if gate._pending:
                token = next(iter(gate._pending))
                gate.resolve_approval(token, True)
                return
            await asyncio.sleep(0.01)

    asyncio.create_task(auto_approve())

    notify, _ = _notify_fn()
    tasks = [{"agent": "feature", "description": "Write output file", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "complete"

    # MockTelegramClient received the APPROVAL NEEDED message
    approval_msgs = [m for m in client.sent_messages if "APPROVAL NEEDED" in m["text"]]
    assert len(approval_msgs) == 1
    assert "write_file" in approval_msgs[0]["text"]

    # Tool ran after approval
    assert "src/out.py" in mocked_tools["written"]


# ---------------------------------------------------------------------------
# Approval gate — denial aborts tool, agent continues
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_deny_aborts_tool(e2e_runner, mocked_tools, monkeypatch):
    """
    Denied tools appear as status=denied in tool_calls_log.
    The agent receives an ABORTED result and can still reach end_turn.
    The file must NOT be written.
    """
    gate = AutoApprovalGate(deny_tools={"write_file", "git_commit", "git_push", "aws_deploy"})
    runner = e2e_runner(gate=gate)

    script = [
        ProviderResponse(
            stop_reason="tool_use",
            text="",
            tool_calls=[
                ToolUseBlock(
                    id="tc1",
                    name="write_file",
                    input={"path": "src/denied.py", "content": "denied"},
                )
            ],
        ),
        # After receiving the ABORTED result the agent stops
        ProviderResponse(stop_reason="end_turn", text="Tool was denied."),
    ]
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(FakeProvider(script)),
    )

    notify, _ = _notify_fn()
    tasks = [{"agent": "feature", "description": "Write a file", "depends_on": []}]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["feature"]["status"] == "complete"
    denied = [c for c in results["feature"]["tool_calls_log"] if c["status"] == "denied"]
    assert len(denied) == 1
    assert denied[0]["tool"] == "write_file"
    assert "src/denied.py" not in mocked_tools["written"]


# ---------------------------------------------------------------------------
# Review FAIL → feature+test escalate to next capability level
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_fail_escalates_feature_test(e2e_runner, mocked_tools, monkeypatch):
    """
    When review returns VERDICT: FAIL, execute_task_list re-runs feature+test
    at the next capability level and repeats review.  On the second attempt
    review returns VERDICT: PASS and the pipeline completes.

    Provider factory call order:
      1 → feature at level 0 (codestral)
      2 → test at level 0
      3 → review at level 0  → VERDICT: FAIL
      4 → feature at level 1 (qwen)
      5 → test at level 1
      6 → review at level 1  → VERDICT: PASS
    """
    runner = e2e_runner()

    write_call = ToolUseBlock(
        id="tc1",
        name="write_file",
        input={"path": "src/feature.py", "content": "def f(): pass"},
    )

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(
            # Level 0
            FakeProvider(
                [
                    ProviderResponse(stop_reason="tool_use", text="", tool_calls=[write_call]),
                    ProviderResponse(stop_reason="end_turn", text="Feature v1."),
                ]
            ),
            FakeProvider(
                [
                    ProviderResponse(stop_reason="end_turn", text="Tests v1."),
                ]
            ),
            FakeProvider(
                [
                    ProviderResponse(
                        stop_reason="end_turn", text="VERDICT: FAIL — needs improvement."
                    ),
                ]
            ),
            # Level 1 (re-run after FAIL)
            FakeProvider(
                [
                    ProviderResponse(stop_reason="tool_use", text="", tool_calls=[write_call]),
                    ProviderResponse(stop_reason="end_turn", text="Feature v2."),
                ]
            ),
            FakeProvider(
                [
                    ProviderResponse(stop_reason="end_turn", text="Tests v2."),
                ]
            ),
            FakeProvider(
                [
                    ProviderResponse(stop_reason="end_turn", text="VERDICT: PASS — looks good."),
                ]
            ),
        ),
    )

    notify, log = _notify_fn()
    tasks = [
        {"agent": "feature", "description": "Add feature function", "depends_on": []},
        {"agent": "test", "description": "Write tests", "depends_on": ["feature"]},
        {"agent": "review", "description": "Review diff", "depends_on": ["test"]},
    ]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    # Final state is PASS
    assert results["review"]["status"] == "complete"
    assert "VERDICT: PASS" in results["review"]["output"]

    texts = _texts(log)

    # Escalation notification was sent
    assert any("Review: FAIL" in t and "re-running" in t for t in texts)

    # Feature and test both ran twice (start notifications)
    feature_starts = [t for t in texts if "Starting feature:" in t]
    test_starts = [t for t in texts if "Starting test:" in t]
    assert len(feature_starts) == 2
    assert len(test_starts) == 2


# ---------------------------------------------------------------------------
# Review NEEDS_CHANGES → feature+test re-run at same capability level
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_needs_changes_triggers_fix_loop(e2e_runner, mocked_tools, monkeypatch):
    """
    When review returns VERDICT: NEEDS_CHANGES, execute_task_list re-runs
    feature+test at the same capability level (no escalation) and repeats review.
    On the second attempt review returns VERDICT: PASS.

    Provider factory call order:
      1 → feature (attempt 1)
      2 → test (attempt 1)
      3 → review (attempt 1) → VERDICT: NEEDS_CHANGES
      4 → feature (attempt 2, fix run)
      5 → test (attempt 2)
      6 → review (attempt 2) → VERDICT: PASS
    """
    runner = e2e_runner()

    write_call = ToolUseBlock(
        id="tc1",
        name="write_file",
        input={"path": "src/feature.py", "content": "def f(): pass"},
    )
    needs_changes_output = (
        "VERDICT: NEEDS_CHANGES\n\nBLOCKING ISSUES:\n"
        "- Missing input validation (utils.py:5)\n\nADVISORY:\n- none\n\nSCREENSHOT: none"
    )

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(
            # Attempt 1
            FakeProvider(
                [
                    ProviderResponse(stop_reason="tool_use", text="", tool_calls=[write_call]),
                    ProviderResponse(stop_reason="end_turn", text="Feature v1."),
                ]
            ),
            FakeProvider([ProviderResponse(stop_reason="end_turn", text="Tests v1.")]),
            FakeProvider([ProviderResponse(stop_reason="end_turn", text=needs_changes_output)]),
            # Attempt 2 (fix run)
            FakeProvider(
                [
                    ProviderResponse(stop_reason="tool_use", text="", tool_calls=[write_call]),
                    ProviderResponse(stop_reason="end_turn", text="Feature v2 with validation."),
                ]
            ),
            FakeProvider([ProviderResponse(stop_reason="end_turn", text="Tests v2.")]),
            FakeProvider(
                [ProviderResponse(stop_reason="end_turn", text="VERDICT: PASS — looks good.")]
            ),
        ),
    )

    notify, log = _notify_fn()
    tasks = [
        {"agent": "feature", "description": "Add feature", "depends_on": []},
        {"agent": "test", "description": "Write tests", "depends_on": ["feature"]},
        {"agent": "review", "description": "Review diff", "depends_on": ["test"]},
    ]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert results["review"]["status"] == "complete"
    assert "VERDICT: PASS" in results["review"]["output"]

    texts = _texts(log)

    # Fix attempt notification was sent
    assert any("NEEDS_CHANGES" in t and "fix attempt" in t for t in texts)

    # Feature ran twice (two Starting feature: notifications)
    assert len([t for t in texts if "Starting feature:" in t]) == 2
    assert len([t for t in texts if "Starting test:" in t]) == 2


@pytest.mark.asyncio
async def test_review_needs_changes_exhausted_gives_up(e2e_runner, mocked_tools, monkeypatch):
    """
    When review keeps returning NEEDS_CHANGES past NEEDS_CHANGES_MAX_RETRIES,
    the pipeline stops and reports exhausted retries.
    """
    from orchestrator.agent_runner import NEEDS_CHANGES_MAX_RETRIES

    runner = e2e_runner()

    write_call = ToolUseBlock(
        id="tc1",
        name="write_file",
        input={"path": "src/feature.py", "content": "def f(): pass"},
    )
    needs_changes_output = (
        "VERDICT: NEEDS_CHANGES\n\nBLOCKING ISSUES:\n- Still broken\n\nSCREENSHOT: none"
    )

    # Build enough providers: initial run + NEEDS_CHANGES_MAX_RETRIES fix runs
    all_providers = []
    for _ in range(NEEDS_CHANGES_MAX_RETRIES + 1):
        all_providers.extend(
            [
                FakeProvider(
                    [
                        ProviderResponse(stop_reason="tool_use", text="", tool_calls=[write_call]),
                        ProviderResponse(stop_reason="end_turn", text="Feature."),
                    ]
                ),
                FakeProvider([ProviderResponse(stop_reason="end_turn", text="Tests.")]),
                FakeProvider([ProviderResponse(stop_reason="end_turn", text=needs_changes_output)]),
            ]
        )

    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(*all_providers),
    )

    notify, log = _notify_fn()
    tasks = [
        {"agent": "feature", "description": "Add feature", "depends_on": []},
        {"agent": "test", "description": "Write tests", "depends_on": ["feature"]},
        {"agent": "review", "description": "Review diff", "depends_on": ["test"]},
    ]
    await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    texts = _texts(log)
    # Exhausted message sent
    assert any("NEEDS_CHANGES" in t and "pipeline complete" in t for t in texts)
    # Feature ran NEEDS_CHANGES_MAX_RETRIES + 1 times
    assert len([t for t in texts if "Starting feature:" in t]) == NEEDS_CHANGES_MAX_RETRIES + 1


# ---------------------------------------------------------------------------
# Phase gate — devops skipped in Phase 1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase_skips_devops(e2e_runner, mocked_tools, monkeypatch):
    """
    With PHASE=1, devops tasks must be skipped with a notification.
    Only feature runs; devops does not appear in results.
    """
    monkeypatch.setenv("PHASE", "1")
    runner = e2e_runner()

    feature_script = [
        ProviderResponse(stop_reason="end_turn", text="Feature done."),
    ]
    monkeypatch.setattr(
        "orchestrator.agent_runner.get_provider",
        make_provider_factory(FakeProvider(feature_script)),
    )

    notify, log = _notify_fn()
    tasks = [
        {"agent": "feature", "description": "Do feature work", "depends_on": []},
        {"agent": "devops", "description": "Deploy to prod", "depends_on": ["feature"]},
    ]
    results = await runner.execute_task_list(tasks=tasks, session_id="s1", notify_fn=notify)

    assert "feature" in results
    assert "devops" not in results
    assert any("Skipping devops" in t for t in _texts(log))
