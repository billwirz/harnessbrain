"""
orchestrator/workspace_manager.py

Manages isolated workspaces for agent sessions.

Each session that targets an external repository gets its own git worktree
under WORKSPACE_BASE/<session_id>/ so concurrent or sequential sessions cannot
corrupt each other's in-progress work.

Lifecycle
---------
  manager.setup(session_id, target)  → resolve target, create worktree if possible
  manager.get(session_id)            → return workspace Path (or None if unset)
  manager.teardown(session_id)       → remove worktree, free resources

Target formats accepted
-----------------------
  /absolute/path/to/repo            local path (git repo or plain directory)
  ~/relative/path                   home-relative path (expanded automatically)
  https://github.com/org/repo       HTTPS clone URL
  git@github.com:org/repo.git       SSH clone URL

Worktree isolation
------------------
If the target is a git repository, a new worktree is created at
WORKSPACE_BASE/<session_id>/ on branch agent/<session_id>. Each agent
sees a clean, branch-isolated working tree. On teardown, the worktree is
removed and the branch is deleted from the source repo.

If the target is not a git repository (plain directory, mounted volume, etc.)
the workspace root is set directly to the target path. Agents are still
sandboxed to that directory via WORKSPACE_ROOT; there is just no branch
isolation.

Environment variables
---------------------
  WORKSPACE_BASE  — parent directory for worktrees and clones
                    default: <harness_root>/workspaces
"""

import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_HARNESS_ROOT = Path(__file__).parent.parent
WORKSPACE_BASE = Path(os.environ.get("WORKSPACE_BASE", str(_HARNESS_ROOT / "workspaces")))
_CLONE_BASE = WORKSPACE_BASE / "clones"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_url(target: str) -> bool:
    return target.startswith(("http://", "https://", "git@", "ssh://"))


def _git(*args, cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd),
        timeout=timeout,
    )


def _is_git_repo(path: Path) -> bool:
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    return result.returncode == 0


# ---------------------------------------------------------------------------
# WorkspaceManager
# ---------------------------------------------------------------------------


class WorkspaceManager:
    """
    Maintains a mapping of session_id → workspace Path and manages the
    git worktree lifecycle for sessions targeting external repositories.
    """

    def __init__(self):
        # session_id → absolute workspace path (the directory agents work in)
        self._workspaces: dict[str, Path] = {}
        # session_id → source repo path (needed for worktree removal on teardown)
        self._worktree_sources: dict[str, Path] = {}

        WORKSPACE_BASE.mkdir(parents=True, exist_ok=True)
        _CLONE_BASE.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def setup(self, session_id: str, target: str) -> Path:
        """
        Resolve *target* to an absolute workspace Path for *session_id*.

        If the target is a git repository, a worktree is created on a new
        branch so the session is fully isolated. Returns the workspace path.

        Calling setup() a second time for the same session is a no-op —
        the existing workspace is returned.
        """
        if session_id in self._workspaces:
            logger.info(
                "Workspace already exists for session %s: %s",
                session_id,
                self._workspaces[session_id],
            )
            return self._workspaces[session_id]

        target_path = self._resolve_target(target, session_id)
        workspace = self._create_workspace(session_id, target_path)
        self._workspaces[session_id] = workspace
        logger.info("Workspace ready — session=%s path=%s", session_id, workspace)
        return workspace

    def get(self, session_id: str) -> Path | None:
        """Return the workspace Path for *session_id*, or None if not set up."""
        return self._workspaces.get(session_id)

    def teardown(self, session_id: str):
        """
        Remove the worktree (if created) and clean up internal state for
        *session_id*. Safe to call even if setup() was never called.
        """
        workspace = self._workspaces.pop(session_id, None)
        source_repo = self._worktree_sources.pop(session_id, None)

        if workspace and source_repo and workspace.exists():
            branch = f"agent/{session_id}"
            logger.info(
                "Removing worktree %s from repo %s (branch %s)",
                workspace,
                source_repo,
                branch,
            )
            r = _git("worktree", "remove", str(workspace), "--force", cwd=source_repo)
            if r.returncode != 0:
                logger.warning("worktree remove failed: %s", r.stderr[:200])
            # Delete the session branch from the source repo
            _git("branch", "-D", branch, cwd=source_repo)
        elif workspace:
            # Non-git plain directory — nothing to remove
            logger.debug(
                "Session %s workspace %s was a plain directory — not removed", session_id, workspace
            )

    def summary(self) -> list[dict]:
        """Return a list of active workspaces for status reporting."""
        return [
            {"session_id": sid, "path": str(path), "is_worktree": sid in self._worktree_sources}
            for sid, path in self._workspaces.items()
        ]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_target(self, target: str, session_id: str) -> Path:
        if _is_url(target):
            return self._clone(target, session_id)
        p = Path(target).expanduser().resolve()
        if not p.exists():
            raise ValueError(
                f"Target path does not exist: {p}. "
                "Provide an absolute path, a ~/relative path, or a clone URL."
            )
        if not p.is_dir():
            raise ValueError(f"Target path is not a directory: {p}")
        return p

    def _clone(self, url: str, session_id: str) -> Path:
        """Clone *url* into the clone base directory and return the clone path."""
        clone_dir = _CLONE_BASE / session_id
        if clone_dir.exists():
            logger.info("Clone already exists at %s — running git pull", clone_dir)
            _git("pull", "--ff-only", cwd=clone_dir, timeout=120)
            return clone_dir

        logger.info("Cloning %s → %s", url, clone_dir)
        result = subprocess.run(
            ["git", "clone", url, str(clone_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if result.returncode != 0:
            raise RuntimeError(f"git clone of {url!r} failed:\n{result.stderr[:500]}")
        return clone_dir

    def _create_workspace(self, session_id: str, target_path: Path) -> Path:
        """
        If *target_path* is a git repo, create an isolated worktree.
        Otherwise return *target_path* directly.
        """
        if not _is_git_repo(target_path):
            logger.info(
                "Target %s is not a git repo — using directory directly (no worktree isolation)",
                target_path,
            )
            return target_path

        worktree_path = WORKSPACE_BASE / session_id
        branch = f"agent/{session_id}"

        if worktree_path.exists():
            logger.info("Worktree path %s already exists — reusing", worktree_path)
            self._worktree_sources[session_id] = target_path
            return worktree_path

        # Try creating a new branch worktree
        r = _git("worktree", "add", str(worktree_path), "-b", branch, cwd=target_path)
        if r.returncode != 0:
            # Branch already exists (e.g. resumed session after crash) — check it out
            logger.info(
                "Branch %r already exists, trying without -b: %s",
                branch,
                r.stderr[:200],
            )
            r = _git("worktree", "add", str(worktree_path), branch, cwd=target_path)

        if r.returncode != 0:
            logger.warning(
                "git worktree add failed (%s) — falling back to direct path",
                r.stderr[:200],
            )
            return target_path

        self._worktree_sources[session_id] = target_path
        logger.info(
            "Created worktree %s on branch %s from %s",
            worktree_path,
            branch,
            target_path,
        )
        return worktree_path
