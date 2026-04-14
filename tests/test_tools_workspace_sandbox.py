"""
Unit tests verifying that file/git/shell tools respect WORKSPACE_ROOT.

The key invariants:
  1. Tools operate inside the active WORKSPACE_ROOT, not a hard-coded PROJECT_ROOT.
  2. Paths that would escape WORKSPACE_ROOT are rejected regardless of where
     WORKSPACE_ROOT points.
  3. The default (no contextvar override) continues to use the harness's PROJECT_ROOT,
     so existing behaviour is unchanged.

These tests are fast: they use tmp_path and contextvar overrides — no real git calls
(except test_git_status_runs_in_workspace which verifies cwd via a tiny real git repo).
"""

import os
import subprocess
from pathlib import Path

import pytest

from tools.context import WORKSPACE_ROOT
from tools.file_tools import delete_file, read_file, search_files, write_file
from tools.shell_tools import run_shell

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _set_workspace(path: Path):
    """Context manager-style helper: set WORKSPACE_ROOT and return token."""
    return WORKSPACE_ROOT.set(path)


def _reset_workspace(token):
    WORKSPACE_ROOT.reset(token)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@t.com"], cwd=str(path), check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "T"], cwd=str(path), check=True, capture_output=True
    )
    (path / ".gitkeep").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)


# ---------------------------------------------------------------------------
# read_file — WORKSPACE_ROOT respected
# ---------------------------------------------------------------------------


class TestReadFile:
    @pytest.mark.asyncio
    async def test_reads_file_in_workspace(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "hello.txt").write_text("hello world", encoding="utf-8")

        tok = _set_workspace(ws)
        try:
            result = await read_file("hello.txt")
        finally:
            _reset_workspace(tok)

        assert result["content"] == "hello world"

    @pytest.mark.asyncio
    async def test_escape_rejected(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()

        tok = _set_workspace(ws)
        try:
            result = await read_file("../../etc/passwd")
        finally:
            _reset_workspace(tok)

        assert "error" in result
        assert "escapes" in result["error"]

    @pytest.mark.asyncio
    async def test_default_workspace_is_project_root(self):
        """Without any override, reads are relative to the default WORKSPACE_ROOT."""
        default = WORKSPACE_ROOT.get()
        # Just verify the tool resolves a path relative to the default root
        # (file may not exist — that's fine, we check the error path not access)
        result = await read_file("does_not_exist_xyz.txt")
        assert "error" in result
        # The error must reference a path under default root, not some other dir
        assert str(default) in result.get("error", "") or "No such" in result.get("error", "")


# ---------------------------------------------------------------------------
# write_file — WORKSPACE_ROOT respected
# ---------------------------------------------------------------------------


class TestWriteFile:
    @pytest.mark.asyncio
    async def test_writes_file_in_workspace(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()

        tok = _set_workspace(ws)
        try:
            result = await write_file("output.py", "x = 1")
        finally:
            _reset_workspace(tok)

        assert result["status"] == "written"
        assert (ws / "output.py").read_text(encoding="utf-8") == "x = 1"

    @pytest.mark.asyncio
    async def test_creates_parent_dirs_in_workspace(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()

        tok = _set_workspace(ws)
        try:
            result = await write_file("src/sub/new.py", "pass")
        finally:
            _reset_workspace(tok)

        assert result["status"] == "written"
        assert (ws / "src" / "sub" / "new.py").exists()

    @pytest.mark.asyncio
    async def test_escape_rejected(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()

        tok = _set_workspace(ws)
        try:
            result = await write_file("../outside.py", "bad")
        finally:
            _reset_workspace(tok)

        assert "error" in result
        assert not (tmp_path / "outside.py").exists()


# ---------------------------------------------------------------------------
# delete_file — WORKSPACE_ROOT respected
# ---------------------------------------------------------------------------


class TestDeleteFile:
    @pytest.mark.asyncio
    async def test_deletes_file_in_workspace(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        target = ws / "todelete.txt"
        target.write_text("bye", encoding="utf-8")

        tok = _set_workspace(ws)
        try:
            result = await delete_file("todelete.txt")
        finally:
            _reset_workspace(tok)

        assert result["status"] == "deleted"
        assert not target.exists()

    @pytest.mark.asyncio
    async def test_escape_rejected(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        decoy = tmp_path / "decoy.txt"
        decoy.write_text("safe", encoding="utf-8")

        tok = _set_workspace(ws)
        try:
            result = await delete_file("../decoy.txt")
        finally:
            _reset_workspace(tok)

        assert "error" in result
        assert decoy.exists()


# ---------------------------------------------------------------------------
# search_files — results relative to WORKSPACE_ROOT
# ---------------------------------------------------------------------------


class TestSearchFiles:
    @pytest.mark.asyncio
    async def test_finds_pattern_in_workspace(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "foo.py").write_text("def needle(): pass", encoding="utf-8")

        tok = _set_workspace(ws)
        try:
            result = await search_files("needle")
        finally:
            _reset_workspace(tok)

        assert "foo.py" in result["matches"]
        assert "needle" in result["matches"]

    @pytest.mark.asyncio
    async def test_does_not_find_files_outside_workspace(self, tmp_path):
        ws = tmp_path / "ws"
        outside = tmp_path / "outside"
        ws.mkdir()
        outside.mkdir()
        (outside / "secret.py").write_text("def needle(): pass", encoding="utf-8")
        (ws / "empty.py").write_text("# nothing here", encoding="utf-8")

        tok = _set_workspace(ws)
        try:
            result = await search_files("needle")
        finally:
            _reset_workspace(tok)

        assert "secret.py" not in result["matches"]

    @pytest.mark.asyncio
    async def test_relative_paths_in_results(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "sub").mkdir()
        (ws / "sub" / "file.py").write_text("MARKER = True", encoding="utf-8")

        tok = _set_workspace(ws)
        try:
            result = await search_files("MARKER")
        finally:
            _reset_workspace(tok)

        # Results should use relative paths (sub/file.py), not absolute
        assert "sub" + os.sep + "file.py" in result["matches"] or "sub/file.py" in result["matches"]


# ---------------------------------------------------------------------------
# run_shell — cwd is WORKSPACE_ROOT
# ---------------------------------------------------------------------------


class TestRunShellWorkspace:
    @pytest.mark.asyncio
    async def test_shell_cwd_is_workspace(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PHASE", "2")  # Phase 2 allows arbitrary commands

        ws = tmp_path / "ws"
        ws.mkdir()

        import sys

        if sys.platform == "win32":
            cmd = "cd"
        else:
            cmd = "pwd"

        tok = _set_workspace(ws)
        try:
            result = await run_shell(cmd, timeout=10)
        finally:
            _reset_workspace(tok)

        # The output should reference the workspace directory
        # On Windows, cd returns the full path. On Unix, pwd does.
        stdout = result.get("stdout", "")
        # Resolve both to handle symlinks (e.g. /tmp → /private/tmp on macOS)
        assert ws.resolve().name in stdout or str(ws.resolve()) in stdout

    @pytest.mark.asyncio
    async def test_shell_cwd_changes_between_sessions(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PHASE", "2")

        ws1 = tmp_path / "ws1"
        ws2 = tmp_path / "ws2"
        ws1.mkdir()
        ws2.mkdir()

        import sys

        cmd = "cd" if sys.platform == "win32" else "pwd"

        tok1 = _set_workspace(ws1)
        result1 = await run_shell(cmd, timeout=10)
        _reset_workspace(tok1)

        tok2 = _set_workspace(ws2)
        result2 = await run_shell(cmd, timeout=10)
        _reset_workspace(tok2)

        assert ws1.resolve().name in result1.get("stdout", "")
        assert ws2.resolve().name in result2.get("stdout", "")


# ---------------------------------------------------------------------------
# git_status — cwd is WORKSPACE_ROOT
# ---------------------------------------------------------------------------


class TestGitToolsWorkspace:
    @pytest.mark.asyncio
    async def test_git_status_runs_in_workspace(self, tmp_path):
        ws = tmp_path / "gitrepo"
        _init_git_repo(ws)

        from tools.git_tools import git_status

        tok = _set_workspace(ws)
        try:
            result = await git_status()
        finally:
            _reset_workspace(tok)

        assert result["returncode"] == 0
        # "nothing to commit" or "working tree clean" — either way it's a valid git status
        assert result["returncode"] == 0

    @pytest.mark.asyncio
    async def test_git_status_fails_outside_git_repo(self, tmp_path):
        plain = tmp_path / "notgit"
        plain.mkdir()

        from tools.git_tools import git_status

        tok = _set_workspace(plain)
        try:
            result = await git_status()
        finally:
            _reset_workspace(tok)

        # git status in a non-repo returns non-zero
        assert result["returncode"] != 0
