"""
tools/git_tools.py

Git operations. Read operations are always permitted.
git_commit and git_push require approval (enforced in agent_runner).

Git commands run in the active WORKSPACE_ROOT so that agents targeting
an external repository commit to that repo's worktree, not the harness.
"""

import logging
import subprocess

from tools.context import WORKSPACE_ROOT

logger = logging.getLogger(__name__)


def _git(*args, timeout: int = 30) -> dict:
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(WORKSPACE_ROOT.get()),
        )
        return {
            "stdout": (result.stdout or "")[:8000],
            "stderr": (result.stderr or "")[:1000],
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"error": f"git {' '.join(args)} timed out"}


async def git_status() -> dict:
    return _git("status")


async def git_diff(ref: str = None) -> dict:
    args = ["diff"]
    if ref:
        args.append(ref)
    return _git(*args)


async def git_commit(message: str) -> dict:
    # Stage all tracked changes then commit
    _git("add", "-u")
    return _git("commit", "-m", message)


async def git_push(branch: str) -> dict:
    return _git("push", "-u", "origin", branch)
