"""
Unit tests for tools/context.py — WORKSPACE_ROOT ContextVar.

Covers:
- Default value is PROJECT_ROOT from the environment
- Setting the var makes .get() return the new value
- reset() restores the previous value
- Different asyncio tasks see independent values (contextvar isolation)
"""

import asyncio
from pathlib import Path

import pytest

from tools.context import WORKSPACE_ROOT


class TestWorkspaceRootDefault:
    def test_default_is_a_path(self):
        assert isinstance(WORKSPACE_ROOT.get(), Path)

    def test_default_is_absolute(self):
        assert WORKSPACE_ROOT.get().is_absolute()


class TestWorkspaceRootOverride:
    def test_set_changes_value(self, tmp_path):
        token = WORKSPACE_ROOT.set(tmp_path)
        try:
            assert WORKSPACE_ROOT.get() == tmp_path
        finally:
            WORKSPACE_ROOT.reset(token)

    def test_reset_restores_previous(self, tmp_path):
        original = WORKSPACE_ROOT.get()
        token = WORKSPACE_ROOT.set(tmp_path)
        WORKSPACE_ROOT.reset(token)
        assert WORKSPACE_ROOT.get() == original

    def test_nested_override(self, tmp_path):
        outer = tmp_path / "outer"
        inner = tmp_path / "inner"
        outer.mkdir()
        inner.mkdir()

        tok1 = WORKSPACE_ROOT.set(outer)
        assert WORKSPACE_ROOT.get() == outer

        tok2 = WORKSPACE_ROOT.set(inner)
        assert WORKSPACE_ROOT.get() == inner

        WORKSPACE_ROOT.reset(tok2)
        assert WORKSPACE_ROOT.get() == outer

        WORKSPACE_ROOT.reset(tok1)


class TestWorkspaceRootConcurrency:
    """ContextVar must be scoped per-task — the whole point for async agents."""

    @pytest.mark.asyncio
    async def test_tasks_see_independent_values(self, tmp_path):
        path_a = tmp_path / "project_a"
        path_b = tmp_path / "project_b"
        path_a.mkdir()
        path_b.mkdir()

        results = {}

        async def run_in_context(name: str, path: Path):
            tok = WORKSPACE_ROOT.set(path)
            await asyncio.sleep(0)  # yield to let the other task run
            results[name] = WORKSPACE_ROOT.get()
            WORKSPACE_ROOT.reset(tok)

        await asyncio.gather(
            run_in_context("a", path_a),
            run_in_context("b", path_b),
        )

        assert results["a"] == path_a
        assert results["b"] == path_b

    @pytest.mark.asyncio
    async def test_parent_value_unaffected_by_child_task(self, tmp_path):
        child_path = tmp_path / "child"
        child_path.mkdir()

        original = WORKSPACE_ROOT.get()

        async def child_task():
            tok = WORKSPACE_ROOT.set(child_path)
            await asyncio.sleep(0)
            assert WORKSPACE_ROOT.get() == child_path
            WORKSPACE_ROOT.reset(tok)

        # asyncio.create_task() copies the current context — the child gets a
        # snapshot. Changes inside the child do NOT propagate back to us.
        task = asyncio.create_task(child_task())
        await task

        assert WORKSPACE_ROOT.get() == original
