"""
E2E tests for workspace isolation — agent_runner.execute_task_list().

Covers:
- WORKSPACE_ROOT contextvar is set to workspace_root during the session
- WORKSPACE_ROOT is restored to its original value after the session
- Tools operate on the workspace directory (file write, shell cwd)
- workspace_root=None falls back to the default WORKSPACE_ROOT (no regression)
- Workspace path is injected into each agent's system prompt
- Two sequential sessions see independent WORKSPACE_ROOT values
"""

import pytest

from providers.base import ProviderResponse, ToolUseBlock
from tests.conftest import FakeProvider, make_provider_factory
from tools.context import WORKSPACE_ROOT

# ---------------------------------------------------------------------------
# Helpers (shared with other E2E tests)
# ---------------------------------------------------------------------------


def _notify_fn():
    log = []

    async def notify(text, media_path=None):
        log.append({"text": text, "media_path": media_path})

    return notify, log


def _texts(log):
    return [n["text"] for n in log]


def _end_turn(text="Done."):
    return ProviderResponse(stop_reason="end_turn", text=text)


# ---------------------------------------------------------------------------
# WORKSPACE_ROOT is set and restored around execute_task_list
# ---------------------------------------------------------------------------


class TestWorkspaceRootLifecycle:
    @pytest.mark.asyncio
    async def test_workspace_root_set_during_session(
        self, e2e_runner, mocked_tools, monkeypatch, tmp_path
    ):
        """WORKSPACE_ROOT seen inside a tool call equals the session workspace_root."""
        workspace = tmp_path / "project"
        workspace.mkdir()

        observed_roots: list = []

        async def spy_write_file(path, content):
            observed_roots.append(WORKSPACE_ROOT.get())
            return {"status": "written", "path": path}

        from tools import TOOL_REGISTRY

        monkeypatch.setitem(TOOL_REGISTRY, "write_file", spy_write_file)

        runner = e2e_runner()
        script = [
            ProviderResponse(
                stop_reason="tool_use",
                text="",
                tool_calls=[
                    ToolUseBlock(
                        id="tc1",
                        name="write_file",
                        input={"path": "main.py", "content": "x = 1"},
                    )
                ],
            ),
            _end_turn(),
        ]
        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            make_provider_factory(FakeProvider(script)),
        )

        notify, _ = _notify_fn()
        tasks = [{"agent": "feature", "description": "Add main.py", "depends_on": []}]
        await runner.execute_task_list(
            tasks=tasks,
            session_id="s1",
            notify_fn=notify,
            workspace_root=workspace,
        )

        assert len(observed_roots) == 1
        assert observed_roots[0] == workspace

    @pytest.mark.asyncio
    async def test_workspace_root_restored_after_session(
        self, e2e_runner, mocked_tools, monkeypatch, tmp_path
    ):
        """WORKSPACE_ROOT is reset to its previous value after execute_task_list."""
        workspace = tmp_path / "project"
        workspace.mkdir()

        original_root = WORKSPACE_ROOT.get()

        runner = e2e_runner()
        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            make_provider_factory(FakeProvider([_end_turn()])),
        )

        notify, _ = _notify_fn()
        tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
        await runner.execute_task_list(
            tasks=tasks,
            session_id="s1",
            notify_fn=notify,
            workspace_root=workspace,
        )

        assert WORKSPACE_ROOT.get() == original_root

    @pytest.mark.asyncio
    async def test_workspace_root_none_does_not_change_default(
        self, e2e_runner, mocked_tools, monkeypatch
    ):
        """workspace_root=None leaves WORKSPACE_ROOT at its default — no regression."""
        original_root = WORKSPACE_ROOT.get()

        observed_roots: list = []

        async def spy_write_file(path, content):
            observed_roots.append(WORKSPACE_ROOT.get())
            return {"status": "written", "path": path}

        from tools import TOOL_REGISTRY

        monkeypatch.setitem(TOOL_REGISTRY, "write_file", spy_write_file)

        runner = e2e_runner()
        script = [
            ProviderResponse(
                stop_reason="tool_use",
                text="",
                tool_calls=[
                    ToolUseBlock(
                        id="tc1",
                        name="write_file",
                        input={"path": "out.py", "content": "pass"},
                    )
                ],
            ),
            _end_turn(),
        ]
        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            make_provider_factory(FakeProvider(script)),
        )

        notify, _ = _notify_fn()
        tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
        await runner.execute_task_list(
            tasks=tasks,
            session_id="s1",
            notify_fn=notify,
            workspace_root=None,
        )

        # Tool ran in the default root
        assert len(observed_roots) == 1
        assert observed_roots[0] == original_root
        assert WORKSPACE_ROOT.get() == original_root


# ---------------------------------------------------------------------------
# Sequential sessions each see their own workspace root
# ---------------------------------------------------------------------------


class TestSequentialSessions:
    @pytest.mark.asyncio
    async def test_sequential_sessions_independent_workspace_roots(
        self, e2e_runner, mocked_tools, monkeypatch, tmp_path
    ):
        """Two back-to-back sessions with different workspace_roots each see the correct root."""
        ws1 = tmp_path / "ws1"
        ws2 = tmp_path / "ws2"
        ws1.mkdir()
        ws2.mkdir()

        observed: dict = {}

        async def spy_write_file(path, content):
            # Record which session wrote, keyed by workspace
            root = WORKSPACE_ROOT.get()
            observed[str(root)] = content
            return {"status": "written", "path": path}

        from tools import TOOL_REGISTRY

        monkeypatch.setitem(TOOL_REGISTRY, "write_file", spy_write_file)

        runner = e2e_runner()

        def make_script(content):
            return [
                ProviderResponse(
                    stop_reason="tool_use",
                    text="",
                    tool_calls=[
                        ToolUseBlock(
                            id="tc1",
                            name="write_file",
                            input={"path": "file.py", "content": content},
                        )
                    ],
                ),
                _end_turn(),
            ]

        tasks = [{"agent": "feature", "description": "Do it", "depends_on": []}]
        notify, _ = _notify_fn()

        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            make_provider_factory(
                FakeProvider(make_script("session_one")),
                FakeProvider(make_script("session_two")),
            ),
        )

        await runner.execute_task_list(
            tasks=tasks, session_id="s1", notify_fn=notify, workspace_root=ws1
        )
        await runner.execute_task_list(
            tasks=tasks, session_id="s2", notify_fn=notify, workspace_root=ws2
        )

        assert observed[str(ws1)] == "session_one"
        assert observed[str(ws2)] == "session_two"


# ---------------------------------------------------------------------------
# Workspace path injected into system prompt
# ---------------------------------------------------------------------------


class TestSystemPromptInjection:
    @pytest.mark.asyncio
    async def test_workspace_path_in_system_prompt(
        self, e2e_runner, mocked_tools, monkeypatch, tmp_path
    ):
        """Every agent receives the workspace path appended to its system prompt."""
        workspace = tmp_path / "project"
        workspace.mkdir()

        captured_systems: list = []

        class CapturingProvider:
            name = "fake"

            def __init__(self):
                self._resp = _end_turn()

            def complete(self, model, system, messages, tools, **kw):
                captured_systems.append(system)
                return self._resp

        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            lambda name: CapturingProvider(),
        )

        runner = e2e_runner()
        notify, _ = _notify_fn()
        tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
        await runner.execute_task_list(
            tasks=tasks,
            session_id="s1",
            notify_fn=notify,
            workspace_root=workspace,
        )

        assert len(captured_systems) >= 1
        assert str(workspace) in captured_systems[0]
        assert "Workspace root" in captured_systems[0]

    @pytest.mark.asyncio
    async def test_no_workspace_system_prompt_contains_default_root(
        self, e2e_runner, mocked_tools, monkeypatch
    ):
        """When workspace_root is None, the system prompt shows the default WORKSPACE_ROOT."""
        default_root = WORKSPACE_ROOT.get()
        captured_systems: list = []

        class CapturingProvider:
            name = "fake"

            def complete(self, model, system, messages, tools, **kw):
                captured_systems.append(system)
                return _end_turn()

        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            lambda name: CapturingProvider(),
        )

        runner = e2e_runner()
        notify, _ = _notify_fn()
        tasks = [{"agent": "feature", "description": "Do something", "depends_on": []}]
        await runner.execute_task_list(
            tasks=tasks,
            session_id="s1",
            notify_fn=notify,
            workspace_root=None,
        )

        assert len(captured_systems) >= 1
        assert str(default_root) in captured_systems[0]


# ---------------------------------------------------------------------------
# File tool sandbox enforced relative to workspace_root
# ---------------------------------------------------------------------------


class TestFileSandboxEnforcement:
    @pytest.mark.asyncio
    async def test_escape_attempt_blocked_in_workspace(self, e2e_runner, monkeypatch, tmp_path):
        """
        A write_file call with a path that escapes the workspace root must be
        blocked by the sandbox, not written to the filesystem.
        """
        workspace = tmp_path / "project"
        workspace.mkdir()

        # Use real write_file (no mocked_tools fixture) so the sandbox check fires
        from tools import TOOL_REGISTRY
        from tools.file_tools import write_file

        monkeypatch.setitem(TOOL_REGISTRY, "write_file", write_file)

        # Also restore git tools to no-ops (not needed, just prevent stray calls)
        runner = e2e_runner()

        escape_path = "../../etc/passwd"
        script = [
            ProviderResponse(
                stop_reason="tool_use",
                text="",
                tool_calls=[
                    ToolUseBlock(
                        id="tc1",
                        name="write_file",
                        input={"path": escape_path, "content": "bad content"},
                    )
                ],
            ),
            _end_turn("Done."),
        ]
        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            make_provider_factory(FakeProvider(script)),
        )

        notify, _ = _notify_fn()
        tasks = [{"agent": "feature", "description": "Escape attempt", "depends_on": []}]
        await runner.execute_task_list(
            tasks=tasks,
            session_id="s1",
            notify_fn=notify,
            workspace_root=workspace,
        )

        # The escape target must not have been written
        escaped = (workspace / escape_path).resolve()
        assert not escaped.exists()
