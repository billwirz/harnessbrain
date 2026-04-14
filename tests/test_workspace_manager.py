"""
Unit tests for orchestrator/workspace_manager.py — WorkspaceManager.

Covers:
- Plain (non-git) directory: workspace set to the target path directly
- Non-existent path: ValueError raised
- Path that is a file (not a dir): ValueError raised
- setup() is idempotent: second call returns same path without re-running git
- get() returns None before setup, path after
- teardown() is safe on unknown session
- summary() reflects active sessions
- Local git repo: worktree created under WORKSPACE_BASE/<session_id>/
- Local git repo: teardown removes worktree directory and session branch
- URL targets are tested via clone logic mocked out (no network)
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestrator.workspace_manager import WorkspaceManager

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _init_git_repo(path: Path) -> None:
    """Initialise a minimal git repo with one commit so worktrees work."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=str(path),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=str(path), check=True, capture_output=True
    )
    # At least one commit is required before worktrees can be created
    (path / "README.md").write_text("init", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)


def _make_manager(tmp_path: Path) -> WorkspaceManager:
    """Return a WorkspaceManager whose WORKSPACE_BASE is inside tmp_path."""
    base = tmp_path / "workspaces"
    base.mkdir()
    with patch("orchestrator.workspace_manager.WORKSPACE_BASE", base):
        mgr = WorkspaceManager()
    # Patch the instance's reference too (it stores WORKSPACE_BASE at class level
    # but we need the instance to use our tmp dir)
    mgr._WORKSPACE_BASE = base
    return mgr, base


# ---------------------------------------------------------------------------
# Plain directory targets
# ---------------------------------------------------------------------------


class TestPlainDirectory:
    def test_plain_dir_returns_target_directly(self, tmp_path):
        plain = tmp_path / "myproject"
        plain.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            path = mgr.setup("session1", str(plain))

        assert path == plain

    def test_plain_dir_not_added_to_worktree_sources(self, tmp_path):
        plain = tmp_path / "myproject"
        plain.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            mgr.setup("session1", str(plain))

        assert "session1" not in mgr._worktree_sources

    def test_home_relative_path_expanded(self, tmp_path):
        plain = tmp_path / "proj"
        plain.mkdir()

        with (
            patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"),
            patch("pathlib.Path.expanduser", return_value=plain),
        ):
            mgr = WorkspaceManager()
            path = mgr.setup("s1", "~/proj")

        assert path == plain


class TestInvalidTargets:
    def test_nonexistent_path_raises(self, tmp_path):
        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            with pytest.raises(ValueError, match="does not exist"):
                mgr.setup("s1", str(tmp_path / "nope"))

    def test_file_path_raises(self, tmp_path):
        f = tmp_path / "afile.txt"
        f.write_text("x", encoding="utf-8")

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            with pytest.raises(ValueError, match="not a directory"):
                mgr.setup("s1", str(f))


# ---------------------------------------------------------------------------
# Idempotency and state queries
# ---------------------------------------------------------------------------


class TestStateQueries:
    def test_get_returns_none_before_setup(self, tmp_path):
        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
        assert mgr.get("unknown") is None

    def test_get_returns_path_after_setup(self, tmp_path):
        plain = tmp_path / "proj"
        plain.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            mgr.setup("s1", str(plain))

        assert mgr.get("s1") == plain

    def test_setup_idempotent(self, tmp_path):
        plain = tmp_path / "proj"
        plain.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            path1 = mgr.setup("s1", str(plain))
            path2 = mgr.setup("s1", str(plain))

        assert path1 == path2

    def test_teardown_unknown_session_is_safe(self, tmp_path):
        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
        mgr.teardown("never-existed")  # must not raise

    def test_teardown_removes_from_get(self, tmp_path):
        plain = tmp_path / "proj"
        plain.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            mgr.setup("s1", str(plain))
            mgr.teardown("s1")

        assert mgr.get("s1") is None

    def test_summary_empty_initially(self, tmp_path):
        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
        assert mgr.summary() == []

    def test_summary_reflects_active_sessions(self, tmp_path):
        p1 = tmp_path / "p1"
        p2 = tmp_path / "p2"
        p1.mkdir()
        p2.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            mgr.setup("s1", str(p1))
            mgr.setup("s2", str(p2))

        ids = {e["session_id"] for e in mgr.summary()}
        assert ids == {"s1", "s2"}

    def test_summary_is_worktree_false_for_plain_dir(self, tmp_path):
        plain = tmp_path / "proj"
        plain.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", tmp_path / "ws"):
            mgr = WorkspaceManager()
            mgr.setup("s1", str(plain))

        entry = mgr.summary()[0]
        assert entry["is_worktree"] is False


# ---------------------------------------------------------------------------
# Git worktree targets (requires real git)
# ---------------------------------------------------------------------------


class TestGitWorktree:
    def test_git_repo_creates_worktree_directory(self, tmp_path):
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        ws_base = tmp_path / "workspaces"
        ws_base.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", ws_base):
            mgr = WorkspaceManager()
            workspace = mgr.setup("sess-abc", str(repo))

        # A worktree was created under WORKSPACE_BASE/sess-abc/
        assert workspace == ws_base / "sess-abc"
        assert workspace.is_dir()

    def test_git_repo_worktree_on_correct_branch(self, tmp_path):
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        ws_base = tmp_path / "workspaces"
        ws_base.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", ws_base):
            mgr = WorkspaceManager()
            workspace = mgr.setup("sess-abc", str(repo))

        # The worktree is on branch agent/sess-abc
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.stdout.strip() == "agent/sess-abc"

    def test_git_repo_summary_is_worktree_true(self, tmp_path):
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        ws_base = tmp_path / "workspaces"
        ws_base.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", ws_base):
            mgr = WorkspaceManager()
            mgr.setup("sess-abc", str(repo))

        assert mgr.summary()[0]["is_worktree"] is True

    def test_git_repo_teardown_removes_worktree_dir(self, tmp_path):
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        ws_base = tmp_path / "workspaces"
        ws_base.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", ws_base):
            mgr = WorkspaceManager()
            workspace = mgr.setup("sess-abc", str(repo))
            assert workspace.is_dir()

            mgr.teardown("sess-abc")

        assert not workspace.exists()

    def test_git_repo_teardown_removes_branch(self, tmp_path):
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        ws_base = tmp_path / "workspaces"
        ws_base.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", ws_base):
            mgr = WorkspaceManager()
            mgr.setup("sess-abc", str(repo))
            mgr.teardown("sess-abc")

        # Branch agent/sess-abc must no longer exist in the source repo
        result = subprocess.run(
            ["git", "branch", "--list", "agent/sess-abc"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.stdout.strip() == ""

    def test_git_repo_idempotent_setup_reuses_worktree(self, tmp_path):
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        ws_base = tmp_path / "workspaces"
        ws_base.mkdir()

        with patch("orchestrator.workspace_manager.WORKSPACE_BASE", ws_base):
            mgr = WorkspaceManager()
            path1 = mgr.setup("sess-abc", str(repo))
            path2 = mgr.setup("sess-abc", str(repo))

        assert path1 == path2


# ---------------------------------------------------------------------------
# URL targets (clone path mocked — no network)
# ---------------------------------------------------------------------------


class TestUrlTarget:
    def test_url_triggers_clone(self, tmp_path):
        ws_base = tmp_path / "workspaces"
        clone_base = ws_base / "clones"
        ws_base.mkdir()
        clone_base.mkdir()

        fake_clone_dir = clone_base / "sess-url"

        with (
            patch("orchestrator.workspace_manager.WORKSPACE_BASE", ws_base),
            patch("orchestrator.workspace_manager._CLONE_BASE", clone_base),
            patch(
                "orchestrator.workspace_manager.WorkspaceManager._clone",
                return_value=fake_clone_dir,
            ) as mock_clone,
            patch("orchestrator.workspace_manager._is_git_repo", return_value=False),
        ):
            fake_clone_dir.mkdir(parents=True)
            mgr = WorkspaceManager()
            mgr.setup("sess-url", "https://github.com/org/repo")

        mock_clone.assert_called_once_with("https://github.com/org/repo", "sess-url")

    def test_https_url_detected_as_url(self):
        from orchestrator.workspace_manager import _is_url

        assert _is_url("https://github.com/org/repo")

    def test_ssh_url_detected_as_url(self):
        from orchestrator.workspace_manager import _is_url

        assert _is_url("git@github.com:org/repo.git")

    def test_local_path_not_detected_as_url(self):
        from orchestrator.workspace_manager import _is_url

        assert not _is_url("/home/user/myproject")
        assert not _is_url("~/myproject")
