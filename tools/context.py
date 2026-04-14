"""
tools/context.py

ContextVar for the active workspace root.

Each agent session sets this before executing tool calls so that file, git,
and shell tools operate on the correct project directory rather than the
harness's own repository root.

Usage (in orchestrator/agent_runner.py):

    from tools.context import WORKSPACE_ROOT

    token = WORKSPACE_ROOT.set(workspace_path)
    try:
        result = await self._run_agentic_loop(...)
    finally:
        WORKSPACE_ROOT.reset(token)

All tool modules import WORKSPACE_ROOT and call .get() at call time — not at
import time — so the contextvar correctly reflects the per-session value inside
asyncio tasks.
"""

import os
from contextvars import ContextVar
from pathlib import Path

_default_root = Path(os.environ.get("PROJECT_ROOT", ".")).resolve()

# The workspace root for the currently-executing agent session.
# Defaults to PROJECT_ROOT (the harness's own directory) so that sessions
# without an external target continue to work unchanged.
WORKSPACE_ROOT: ContextVar[Path] = ContextVar("workspace_root", default=_default_root)
