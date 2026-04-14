"""
scripts/smoke_workspace.py

Smoke test for workspace isolation end-to-end.

Creates a fresh temporary git repository, points the harness at it via the
WorkspaceManager, runs the full feature → test → review pipeline against
live provider APIs, then verifies the results and cleans everything up.

The temporary repo is deleted on completion regardless of pass/fail.
Arena or any other real project is never touched.

Usage:
    python scripts/smoke_workspace.py

Exit code:
    0 — all checks passed
    1 — one or more checks failed
"""

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

TASK = (
    "Create a file called calculator.py containing a Python function "
    "`multiply(a, b)` that returns the product of two numbers. "
    "Include a module-level docstring."
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PASS = "\033[32mPASS\033[0m"  # noqa: S105 — ANSI colour string, not a password
FAIL = "\033[31mFAIL\033[0m"
checks: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = ""):
    status = PASS if condition else FAIL
    checks.append((name, condition, detail))
    print(f"  [{status}] {name}" + (f"  ({detail})" if detail else ""))


def _init_git_repo(path: str):
    for cmd in [
        ["git", "init"],
        ["git", "config", "user.email", "smoke@test.com"],
        ["git", "config", "user.name", "Smoke Test"],
    ]:
        subprocess.run(cmd, cwd=path, check=True, capture_output=True)
    readme = Path(path) / "README.md"
    with readme.open("w", encoding="utf-8") as f:
        f.write("# smoke-target\nTemporary repo for workspace smoke test.\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def main() -> int:
    from pathlib import Path

    from orchestrator.agent_runner import AgentRunner
    from orchestrator.approval_gate import ApprovalGate
    from orchestrator.state_store import StateStore
    from orchestrator.task_planner import TaskPlanner
    from orchestrator.workspace_manager import WORKSPACE_BASE, WorkspaceManager
    from tools.context import WORKSPACE_ROOT

    # Use a dedicated state file; always start fresh
    state_file = Path("runtime") / "smoke_workspace_state.json"
    state_file.parent.mkdir(exist_ok=True)
    if state_file.exists():
        state_file.unlink()
    os.environ["STATE_FILE"] = str(state_file)

    # ------------------------------------------------------------------ #
    # 1. Create a fresh temporary git repo (the "external project")
    # ------------------------------------------------------------------ #
    target_repo = tempfile.mkdtemp(prefix="harness_smoke_")
    print(f"\n{'=' * 60}")
    print("WORKSPACE ISOLATION SMOKE TEST")
    print(f"{'=' * 60}")
    print(f"\nTarget repo : {target_repo}")
    print(f"Task        : {TASK[:80]}...")

    try:
        _init_git_repo(target_repo)
        print("Git repo    : initialised\n")

        # ------------------------------------------------------------------ #
        # 2. Set up workspace via WorkspaceManager
        # ------------------------------------------------------------------ #
        ws_base = WORKSPACE_BASE
        ws_base.mkdir(parents=True, exist_ok=True)
        session_id = "smoke_workspace"

        wm = WorkspaceManager()
        workspace = wm.setup(session_id, target_repo)
        print(f"Workspace   : {workspace}")

        # ------------------------------------------------------------------ #
        # 3. Pre-flight checks
        # ------------------------------------------------------------------ #
        print("\n--- Pre-flight ---")
        check(
            "workspace directory exists",
            workspace.is_dir(),
            str(workspace),
        )
        check(
            "workspace is a git worktree",
            (workspace / ".git").exists()
            or subprocess.run(
                ["git", "rev-parse", "--git-dir"], cwd=str(workspace), capture_output=True
            ).returncode
            == 0,
        )
        check(
            "workspace on branch agent/smoke_workspace",
            subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout.strip()
            == "agent/smoke_workspace",
        )
        check(
            "WORKSPACE_ROOT default is NOT target repo",
            WORKSPACE_ROOT.get() != workspace,
            "contextvar not yet overridden — correct",
        )

        # ------------------------------------------------------------------ #
        # 4. Run pipeline
        # ------------------------------------------------------------------ #
        print("\n--- Pipeline ---")

        auto_deny = {"git_commit", "git_push", "aws_deploy"}
        approved_tools: list[str] = []
        denied_tools: list[str] = []

        class SmokeApprovalGate(ApprovalGate):
            async def request_approval(self, agent, tool, tool_input, session_id):
                if tool in auto_deny:
                    denied_tools.append(tool)
                    return False
                approved_tools.append(tool)
                return True

        state_store = StateStore()
        gate = SmokeApprovalGate(state_store=state_store)
        runner = AgentRunner(
            state_store=state_store,
            approval_gate=gate,
            workspace_manager=wm,
        )
        planner = TaskPlanner()

        notifications: list[str] = []

        async def notify(text: str, media_path: str = None):
            notifications.append(text)
            label = "[screenshot]" if media_path else "[notify]"
            print(f"  {label} {text[:100]}")

        print("  [planner] decomposing task...")
        tasks = planner.plan(TASK, phase=1)
        agents_planned = [t["agent"] for t in tasks]
        print(f"  [planner] agents: {agents_planned}")

        t0 = time.time()
        results = await runner.execute_task_list(
            tasks=tasks,
            session_id=session_id,
            notify_fn=notify,
            workspace_root=workspace,
        )
        elapsed = time.time() - t0
        print(f"  [runner] completed in {elapsed:.1f}s\n")

        # ------------------------------------------------------------------ #
        # 5. Result checks
        # ------------------------------------------------------------------ #
        print("--- Result checks ---")

        feature_result = results.get("feature", {})
        check(
            "feature agent completed",
            feature_result.get("status") == "complete",
            feature_result.get("status", "missing"),
        )

        # Was a file written into the workspace (not the harness)?
        written_files = [
            c
            for c in feature_result.get("tool_calls_log", [])
            if c["tool"] == "write_file" and c["status"] == "ok"
        ]
        check(
            "feature agent called write_file",
            len(written_files) > 0,
            f"{len(written_files)} write(s)",
        )

        # calculator.py should exist in the workspace
        calc_path = workspace / "calculator.py"
        check(
            "calculator.py written to workspace (not harness)",
            calc_path.exists(),
            str(calc_path),
        )

        if calc_path.exists():
            content = calc_path.read_text(encoding="utf-8")
            check(
                "calculator.py contains multiply function",
                "multiply" in content,
                f"{len(content)} bytes",
            )
            # Worktrees live under workspaces/ (inside harness) by design — that's fine.
            # The critical invariant is that the file does NOT exist in the harness's
            # own working tree (i.e. the harness root, ignoring the workspaces/ subdir).
            harness_root = Path(__file__).parent.parent
            harness_copy = harness_root / "calculator.py"
            check(
                "file not written to harness working tree root",
                not harness_copy.exists(),
                f"harness root clean: {harness_root}",
            )

        check(
            "review agent ran",
            "review" in results,
            str(list(results.keys())),
        )

        review_output = results.get("review", {}).get("output", "")
        check(
            "review produced a verdict",
            "VERDICT" in (review_output or "").upper(),
            (review_output or "")[:80],
        )

        check(
            "WORKSPACE_ROOT restored to default after session",
            WORKSPACE_ROOT.get() != workspace,
            f"current={WORKSPACE_ROOT.get()}",
        )

        # ------------------------------------------------------------------ #
        # 6. Teardown checks
        # ------------------------------------------------------------------ #
        print("\n--- Teardown ---")
        wm.teardown(session_id)

        check(
            "worktree removed after teardown",
            not workspace.exists(),
            str(workspace),
        )
        branch_result = subprocess.run(
            ["git", "branch", "--list", "agent/smoke_workspace"],
            cwd=target_repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        check(
            "session branch removed from source repo",
            branch_result.stdout.strip() == "",
        )
        check(
            "WorkspaceManager.get() returns None after teardown",
            wm.get(session_id) is None,
        )

    finally:
        # Always delete the temporary repo
        shutil.rmtree(target_repo, ignore_errors=True)
        if state_file.exists():
            state_file.unlink()
        print(f"\n[cleanup] Temporary repo deleted: {target_repo}")

    # ------------------------------------------------------------------ #
    # Summary
    # ------------------------------------------------------------------ #
    passed = sum(1 for _, ok, _ in checks if ok)
    total = len(checks)
    print(f"\n{'=' * 60}")
    print(f"RESULT: {passed}/{total} checks passed")
    print(f"{'=' * 60}\n")

    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
