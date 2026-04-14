"""
scripts/run_real_e2e.py

Live end-to-end smoke test — real provider API calls, mock Telegram bridge.

Runs the full pipeline (feature → test → review) on a small throwaway task.
All agent output (notifications, approval decisions) is printed to stdout.
Files written by agents go into runtime/e2e_scratch/ so they're easy to
inspect without polluting the repo.

Usage:
    python scripts/run_real_e2e.py

Requirements:
    - ANTHROPIC_API_KEY (and optionally OPENROUTER_API_KEY, GEMINI_API_KEY)
      set in .env or the environment.
    - playwright install chromium  (needed once for screenshot support)

What it does:
    1. Plans a tiny coding task (write an add() function)
    2. Runs feature → test → review agents against live provider APIs
    3. Prints every notification and gate decision as they happen
    4. Summarises results, artifacts, and notifications at the end

What it does NOT do:
    - Make any real Telegram calls (bridge is mocked)
    - Commit or push code (git_commit/git_push are auto-denied)
    - Modify files outside runtime/e2e_scratch/
"""

import asyncio
import logging
import os
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

# Force UTF-8 output so agent text with emojis doesn't crash on Windows cp1252
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("anthropic").setLevel(logging.WARNING)

TASK = "Write a Python function called `add(a, b)` that returns the sum of two numbers."

# Route all written files to a dedicated scratch dir so they don't pollute the repo
SCRATCH_DIR = str(_REPO_ROOT / "runtime" / "e2e_scratch")
os.environ["PROJECT_ROOT"] = SCRATCH_DIR
Path(SCRATCH_DIR).mkdir(parents=True, exist_ok=True)

# Use a dedicated state file — always start fresh
_STATE_FILE = str(_REPO_ROOT / "runtime" / "e2e_state.json")
os.environ["STATE_FILE"] = _STATE_FILE
if Path(_STATE_FILE).exists():
    Path(_STATE_FILE).unlink()


async def main():
    from orchestrator.agent_runner import AgentRunner
    from orchestrator.approval_gate import ApprovalGate
    from orchestrator.state_store import StateStore
    from orchestrator.task_planner import TaskPlanner

    # ------------------------------------------------------------------ #
    # Notification channel: print everything, record for summary
    # ------------------------------------------------------------------ #
    messages_out: list[dict] = []

    async def notify(text: str, media_path: str = None):
        messages_out.append({"text": text, "media_path": media_path})
        sep = "-" * 60
        print(f"\n{sep}")
        if media_path:
            print(f"[SCREENSHOT] {media_path}")
        print(f"[NOTIFICATION]\n{text}")
        print(sep)

    # ------------------------------------------------------------------ #
    # Approval gate: auto-approve write_file/delete; deny git_commit/push
    # ------------------------------------------------------------------ #
    auto_deny = {"git_commit", "git_push", "aws_deploy"}

    class LiveApprovalGate(ApprovalGate):
        async def request_approval(self, agent, tool, tool_input, session_id):
            if tool in auto_deny:
                print(f"\n[GATE] AUTO-DENY  {agent}/{tool}")
                return False
            print(f"\n[GATE] AUTO-APPROVE  {agent}/{tool}  input={str(tool_input)[:120]}")
            return True

    state = StateStore()
    gate = LiveApprovalGate(state_store=state)
    runner = AgentRunner(state_store=state, approval_gate=gate)
    planner = TaskPlanner()

    # ------------------------------------------------------------------ #
    # Plan
    # ------------------------------------------------------------------ #
    print(f"\n{'=' * 60}")
    print(f"TASK: {TASK}")
    print(f"{'=' * 60}\n")
    print("[PLANNER] Decomposing task...")
    t0 = time.time()
    tasks = planner.plan(TASK, phase=1)
    print(f"[PLANNER] Plan ({time.time() - t0:.1f}s):")
    for t in tasks:
        print(f"  {t['agent']:10s}  depends_on={t['depends_on']}")
        print(f"             {t['description'][:100]}")

    # ------------------------------------------------------------------ #
    # Execute
    # ------------------------------------------------------------------ #
    print("\n[RUNNER] Starting execute_task_list ...\n")
    t0 = time.time()
    results = await runner.execute_task_list(
        tasks=tasks,
        session_id="real_e2e",
        notify_fn=notify,
    )
    elapsed = time.time() - t0

    # ------------------------------------------------------------------ #
    # Summary
    # ------------------------------------------------------------------ #
    print(f"\n{'=' * 60}")
    print(f"RESULTS  ({elapsed:.1f}s total)")
    print("=" * 60)
    for agent, result in results.items():
        status = result["status"]
        output_preview = (result["output"] or "")[:400]
        tools_used = [c["tool"] for c in result.get("tool_calls_log", [])]
        artifacts = result.get("artifacts", [])
        print(f"\n  [{agent.upper()}]  status={status}")
        print(f"  tools used: {tools_used}")
        if artifacts:
            print(f"  artifacts:  {artifacts}")
        print(f"  output:\n{output_preview}")

    print(f"\n{'=' * 60}")
    print(f"FILES WRITTEN TO {SCRATCH_DIR}:")
    for root, dirs, files in os.walk(SCRATCH_DIR):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            path = Path(root) / f
            size = path.stat().st_size
            rel = os.path.relpath(path, SCRATCH_DIR)
            print(f"  {rel}  ({size} bytes)")

    print(f"\n{'=' * 60}")
    print(f"NOTIFICATIONS SENT: {len(messages_out)}")
    for i, m in enumerate(messages_out, 1):
        tag = "[screenshot]" if m["media_path"] else ""
        print(f"  {i:2d}. {tag} {m['text'][:80]!r}")


if __name__ == "__main__":
    asyncio.run(main())
