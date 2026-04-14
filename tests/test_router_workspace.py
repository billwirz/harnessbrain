"""
Unit tests for bridge/router.py — workspace target prefix parsing.

Covers _parse_target() exhaustively:
- All supported label formats: repo:, project:, target:, @
- Separator variants: colon, dash (-), en-dash (–), em-dash (—), whitespace-only
- Path variants: ~/relative, /absolute, https:// URL, git@ URL
- Whitespace trimming around label, path, and task text
- No prefix: returns (None, original text) unchanged
- Edge cases: empty task text after prefix, only whitespace after prefix

Integration: Router._run_task() sets up a workspace and passes workspace_root
to execute_task_list() when a valid target prefix is present.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from bridge.router import Router, _parse_target
from bridge.schemas import InboundMessage

# ---------------------------------------------------------------------------
# _parse_target — label formats
# ---------------------------------------------------------------------------


class TestParseLabelFormats:
    def test_repo_colon_label(self):
        target, task = _parse_target("repo: ~/projects/myapp  add dark mode")
        assert target == "~/projects/myapp"
        assert task == "add dark mode"

    def test_project_colon_label(self):
        target, task = _parse_target("project: /abs/path fix login")
        assert target == "/abs/path"
        assert task == "fix login"

    def test_target_colon_label(self):
        target, task = _parse_target("target: /srv/app  do stuff")
        assert target == "/srv/app"
        assert task == "do stuff"

    def test_at_prefix(self):
        target, task = _parse_target("@~/myapp: implement OAuth")
        assert target == "~/myapp"
        assert task == "implement OAuth"

    def test_label_case_insensitive(self):
        target, task = _parse_target("REPO: /path/to/app  task")
        assert target == "/path/to/app"
        assert task == "task"

    def test_label_with_extra_whitespace(self):
        # \s*:\s* means spaces around the colon are accepted (intentionally permissive)
        target, task = _parse_target("repo :  /path  task text")
        assert target == "/path"
        assert task == "task text"


# ---------------------------------------------------------------------------
# _parse_target — separator variants
# ---------------------------------------------------------------------------


class TestParseSeparatorVariants:
    def test_colon_separator(self):
        target, task = _parse_target("repo: /path/to/repo: do the thing")
        assert target == "/path/to/repo"
        assert task == "do the thing"

    def test_dash_separator(self):
        target, task = _parse_target("repo: /path/to/repo - do the thing")
        assert target == "/path/to/repo"
        assert task == "do the thing"

    def test_em_dash_separator(self):
        target, task = _parse_target("repo: /path/to/repo — do the thing")
        assert target == "/path/to/repo"
        assert task == "do the thing"

    def test_whitespace_only_separator(self):
        target, task = _parse_target("repo: /path/to/repo do the thing")
        assert target == "/path/to/repo"
        assert task == "do the thing"


# ---------------------------------------------------------------------------
# _parse_target — path variants
# ---------------------------------------------------------------------------


class TestParsePathVariants:
    def test_tilde_relative_path(self):
        target, _ = _parse_target("repo: ~/projects/app  task")
        assert target == "~/projects/app"

    def test_absolute_path(self):
        target, _ = _parse_target("repo: /home/user/app  task")
        assert target == "/home/user/app"

    def test_windows_drive_path_backslash(self):
        target, task = _parse_target(r"repo: C:\Users\billa\myapp  add feature")
        assert target == r"C:\Users\billa\myapp"
        assert task == "add feature"

    def test_windows_drive_path_forward_slash(self):
        target, task = _parse_target("repo: C:/Users/billa/myapp  add feature")
        assert target == "C:/Users/billa/myapp"
        assert task == "add feature"

    def test_https_url(self):
        target, task = _parse_target("target: https://github.com/org/repo  add unit tests")
        assert target == "https://github.com/org/repo"
        assert task == "add unit tests"

    def test_ssh_url(self):
        target, task = _parse_target("repo: git@github.com:org/repo.git  fix the bug")
        assert target == "git@github.com:org/repo.git"
        assert task == "fix the bug"


# ---------------------------------------------------------------------------
# _parse_target — no prefix cases
# ---------------------------------------------------------------------------


class TestParseNoPrefix:
    def test_plain_message_unchanged(self):
        text = "add a login page to the app"
        target, task = _parse_target(text)
        assert target is None
        assert task == text

    def test_path_without_label_no_match(self):
        # A bare Unix path with no label should not match (too ambiguous)
        text = "/path/to/project add feature"
        target, task = _parse_target(text)
        assert target is None
        assert task == text

    def test_empty_string(self):
        target, task = _parse_target("")
        assert target is None
        assert task == ""

    def test_approve_token_not_matched(self):
        # APPROVE messages must reach the approval gate, not the workspace parser
        target, task = _parse_target("APPROVE A1B2C3D4")
        assert target is None


# ---------------------------------------------------------------------------
# _parse_target — bare Windows drive paths (no label required)
# ---------------------------------------------------------------------------


class TestParseBareWindowsPath:
    """Windows drive paths are unambiguous, so no keyword prefix is needed."""

    def test_bare_windows_path_backslash_dash_separator(self):
        target, task = _parse_target(
            r"C:\Users\billa\Code\arena - create a function that adds one plus one"
        )
        assert target == r"C:\Users\billa\Code\arena"
        assert task == "create a function that adds one plus one"

    def test_bare_windows_path_forward_slash(self):
        target, task = _parse_target("D:/Projects/myapp — add dark mode")
        assert target == "D:/Projects/myapp"
        assert task == "add dark mode"

    def test_bare_windows_path_space_separator(self):
        target, task = _parse_target(r"C:\Code\arena fix the login bug")
        assert target == r"C:\Code\arena"
        assert task == "fix the login bug"

    def test_bare_windows_path_lowercase_drive(self):
        target, task = _parse_target(r"c:\projects\app - add tests")
        assert target == r"c:\projects\app"
        assert task == "add tests"

    def test_bare_windows_path_task_text_is_stripped(self):
        _, task = _parse_target(r"C:\Code\app -   task with spaces   ")
        assert task == "task with spaces"


# ---------------------------------------------------------------------------
# _parse_target — whitespace trimming
# ---------------------------------------------------------------------------


class TestParseWhitespaceTrimming:
    def test_task_text_is_stripped(self):
        _, task = _parse_target("repo: /path/app    task with spaces    ")
        # task text should have leading/trailing whitespace stripped
        assert task == "task with spaces"

    def test_multiline_task_text_preserved(self):
        _, task = _parse_target("repo: /path/app\ntask line one\ntask line two")
        # Newline-separated task text should be preserved (DOTALL mode)
        assert "task line one" in task


# ---------------------------------------------------------------------------
# Router._run_task — workspace setup called on valid prefix
# ---------------------------------------------------------------------------


class TestRouterRunTaskWorkspace:
    def _make_msg(self, text: str) -> InboundMessage:
        return InboundMessage(
            sender="user1",
            text=text,
            session_id="sess1",
            timestamp=0.0,
        )

    def _unix_path_msg(self, task: str) -> tuple[str, str]:
        """Return (target_str, full_message) using a Unix-style absolute path.

        Tests that exercise the router's workspace setup use a hard-coded Unix path
        so the test is path-format independent — the regex must match it on all
        platforms.  The mock WorkspaceManager.setup never resolves the path on disk.
        """
        target = "/projects/myapp"
        return target, f"repo: {target}  {task}"

    @pytest.mark.asyncio
    async def test_workspace_setup_called_for_prefixed_message(self):
        target_str, full_msg = self._unix_path_msg("add dark mode")
        fake_workspace = Path("/projects/myapp")

        mock_runner = MagicMock()
        mock_runner.workspaces = MagicMock()
        mock_runner.workspaces.setup = MagicMock(return_value=fake_workspace)
        mock_runner.execute_task_list = AsyncMock(return_value={})
        mock_runner.state = MagicMock()
        mock_runner.gate = MagicMock()

        mock_planner = MagicMock()
        mock_planner.plan = MagicMock(
            return_value=[{"agent": "feature", "description": "add dark mode", "depends_on": []}]
        )

        from bridge.mock_telegram import MockTelegramClient

        client = MockTelegramClient()

        router = Router(runner=mock_runner, planner=mock_planner, telegram_client=client)
        await router._run_task(self._make_msg(full_msg))

        mock_runner.workspaces.setup.assert_called_once_with("sess1", target_str)

    @pytest.mark.asyncio
    async def test_workspace_root_passed_to_execute_task_list(self):
        target_str, full_msg = self._unix_path_msg("add dark mode")
        fake_workspace = Path("/projects/myapp")

        mock_runner = MagicMock()
        mock_runner.workspaces = MagicMock()
        mock_runner.workspaces.setup = MagicMock(return_value=fake_workspace)
        mock_runner.execute_task_list = AsyncMock(return_value={})
        mock_runner.state = MagicMock()
        mock_runner.gate = MagicMock()

        mock_planner = MagicMock()
        mock_planner.plan = MagicMock(
            return_value=[{"agent": "feature", "description": "add dark mode", "depends_on": []}]
        )

        from bridge.mock_telegram import MockTelegramClient

        client = MockTelegramClient()

        router = Router(runner=mock_runner, planner=mock_planner, telegram_client=client)
        await router._run_task(self._make_msg(full_msg))

        call_kwargs = mock_runner.execute_task_list.call_args
        assert call_kwargs.kwargs["workspace_root"] == fake_workspace

    @pytest.mark.asyncio
    async def test_no_prefix_passes_none_workspace_root(self, tmp_path):
        mock_runner = MagicMock()
        mock_runner.workspaces = MagicMock()
        mock_runner.execute_task_list = AsyncMock(return_value={})
        mock_runner.state = MagicMock()
        mock_runner.gate = MagicMock()

        mock_planner = MagicMock()
        mock_planner.plan = MagicMock(
            return_value=[{"agent": "feature", "description": "add dark mode", "depends_on": []}]
        )

        from bridge.mock_telegram import MockTelegramClient

        client = MockTelegramClient()

        router = Router(runner=mock_runner, planner=mock_planner, telegram_client=client)

        msg = self._make_msg("add dark mode")
        await router._run_task(msg)

        call_kwargs = mock_runner.execute_task_list.call_args
        assert call_kwargs.kwargs["workspace_root"] is None
        mock_runner.workspaces.setup.assert_not_called()

    @pytest.mark.asyncio
    async def test_workspace_setup_failure_sends_notification(self, tmp_path):
        mock_runner = MagicMock()
        mock_runner.workspaces = MagicMock()
        mock_runner.workspaces.setup = MagicMock(
            side_effect=ValueError("Target path does not exist: /nope")
        )
        mock_runner.execute_task_list = AsyncMock(return_value={})
        mock_runner.state = MagicMock()
        mock_runner.gate = MagicMock()

        mock_planner = MagicMock()

        from bridge.mock_telegram import MockTelegramClient

        client = MockTelegramClient()

        router = Router(runner=mock_runner, planner=mock_planner, telegram_client=client)

        msg = self._make_msg("repo: /nope  add dark mode")
        await router._run_task(msg)

        # execute_task_list must NOT have been called
        mock_runner.execute_task_list.assert_not_called()

        # Error notification was sent
        error_msgs = [m for m in client.sent_messages if "Could not set up workspace" in m["text"]]
        assert len(error_msgs) == 1

    @pytest.mark.asyncio
    async def test_task_text_stripped_of_prefix_before_planner(self):
        target_str, full_msg = self._unix_path_msg("add dark mode toggle")
        fake_workspace = Path("/projects/myapp")

        mock_runner = MagicMock()
        mock_runner.workspaces = MagicMock()
        mock_runner.workspaces.setup = MagicMock(return_value=fake_workspace)
        mock_runner.execute_task_list = AsyncMock(return_value={})
        mock_runner.state = MagicMock()
        mock_runner.gate = MagicMock()

        captured_plan_input = []
        mock_planner = MagicMock()
        mock_planner.plan = MagicMock(
            side_effect=lambda text, phase: captured_plan_input.append(text) or []
        )

        from bridge.mock_telegram import MockTelegramClient

        client = MockTelegramClient()

        router = Router(runner=mock_runner, planner=mock_planner, telegram_client=client)
        await router._run_task(self._make_msg(full_msg))

        # Planner receives only the task text — the repo prefix is stripped
        assert len(captured_plan_input) == 1
        assert captured_plan_input[0] == "add dark mode toggle"
        assert target_str not in captured_plan_input[0]


# ---------------------------------------------------------------------------
# Router._resume_session — workspace_root restored from state
# ---------------------------------------------------------------------------


class TestRouterResumeSessionWorkspace:
    def _make_msg(self, text: str) -> InboundMessage:
        return InboundMessage(
            sender="user1",
            text=text,
            session_id="sess1",
            timestamp=0.0,
        )

    @pytest.mark.asyncio
    async def test_resume_passes_workspace_root_from_state(self):
        """When resuming, the persisted workspace_root must be restored."""
        saved_workspace = "/projects/myapp"

        mock_runner = MagicMock()
        mock_runner.state = MagicMock()
        mock_runner.state.get = MagicMock(
            side_effect=lambda sid, key, default=None: {
                "task_queue": [{"agent": "feature", "description": "add x", "depends_on": []}],
                "completed_agents": [],
                "workspace_root": saved_workspace,
            }.get(key, default)
        )
        mock_runner.execute_task_list = AsyncMock(return_value={})
        mock_runner.gate = MagicMock()

        from bridge.mock_telegram import MockTelegramClient

        client = MockTelegramClient()

        router = Router(runner=mock_runner, planner=MagicMock(), telegram_client=client)
        await router._resume_session(self._make_msg("continue"))

        call_kwargs = mock_runner.execute_task_list.call_args
        assert call_kwargs.kwargs["workspace_root"] == Path(saved_workspace)

    @pytest.mark.asyncio
    async def test_resume_passes_none_when_no_workspace_in_state(self):
        """Sessions without a workspace must resume with workspace_root=None."""
        mock_runner = MagicMock()
        mock_runner.state = MagicMock()
        mock_runner.state.get = MagicMock(
            side_effect=lambda sid, key, default=None: {
                "task_queue": [{"agent": "feature", "description": "add x", "depends_on": []}],
                "completed_agents": [],
            }.get(key, default)
        )
        mock_runner.execute_task_list = AsyncMock(return_value={})
        mock_runner.gate = MagicMock()

        from bridge.mock_telegram import MockTelegramClient

        client = MockTelegramClient()

        router = Router(runner=mock_runner, planner=MagicMock(), telegram_client=client)
        await router._resume_session(self._make_msg("continue"))

        call_kwargs = mock_runner.execute_task_list.call_args
        assert call_kwargs.kwargs["workspace_root"] is None
