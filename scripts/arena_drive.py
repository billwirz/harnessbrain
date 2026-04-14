"""
scripts/arena_drive.py

Driver script for iterative harness improvement using the arena repo as target.

Each run:
  1. Checks OpenRouter credit balance — aborts if cumulative arena spend >= SPEND_CAP_USD
     or if remaining balance drops below CREDIT_FLOOR_USD
  2. Cleans up stale worktrees from interrupted previous sessions
  3. Sets up an isolated git worktree of the arena repo
  4. Runs a task through the full harness pipeline (architect → feature → test → review)
  5. Collects and prints session metrics
  6. Saves metrics to runtime/arena_metrics.jsonl for trend analysis
  7. Tears down the workspace

Key differences from the original:
  - Stale-worktree cleanup at startup (handles interrupted sessions)
  - CCL (Conversational Command Layer) outbound humanization — status messages
    are rewritten by a cheap LLM so they read naturally (same as the Telegram path)
  - APPROVE/DENY shown in the exact format a human would see; auto-handled
    for the arena (writes ✓, commits/pushes ✗) so experiments run unattended
  - agent_state.json polled every 5 s; changes printed inline
  - Runs two tasks back-to-back then prints a comparison report

Usage:
    python scripts/arena_drive.py
    python scripts/arena_drive.py --session-id my-run-01 [--approve-all] [--no-ccl]

Ground rules enforced here:
  - CREDIT_FLOOR_USD = 8.00   never let balance drop below this
  - SPEND_CAP_USD    = 1.50   cumulative arena spend ceiling (tracked via usage delta)
  - write_file / delete_file are auto-approved (we want code to land in arena)
  - git_commit / git_push are always denied (no accidental pushes)
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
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
logging.getLogger("orchestrator.agent_runner").setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

ARENA_PATH = Path(os.environ.get("ARENA_PATH", r"C:\Users\billa\Code\arena"))
METRICS_FILE = Path("runtime/arena_metrics.jsonl")
STATE_FILE = Path(os.environ.get("STATE_FILE", "runtime/agent_state.json"))
SPEND_CAP_USD = 1.50
CREDIT_FLOOR_USD = 8.00
STATE_POLL_INTERVAL = 5  # seconds between state polls

_ALWAYS_DENY = {"git_commit", "git_push", "aws_deploy"}

# The two tasks run back-to-back in the experiment
EXPERIMENT_TASKS = [
    (
        "Add a Python module `utils/greet.py` with a single function "
        "`greet(name: str) -> str` that returns `f'Hello, {name}!'`. "
        "Include a docstring and type hints."
    ),
    (
        "Add a Python module `utils/calculator.py` with four functions: "
        "`add(a: int, b: int) -> int`, `subtract(a: int, b: int) -> int`, "
        "`multiply(a: int, b: int) -> int`, `divide(a: int, b: int) -> float`. "
        "divide should raise ValueError if b is 0. Include docstrings and type hints."
    ),
]


# ---------------------------------------------------------------------------
# Arena initialization
# ---------------------------------------------------------------------------


def _ensure_arena_ready(arena: Path) -> None:
    """Ensure arena is a valid git repo with at least one commit."""
    if not arena.exists():
        arena.mkdir(parents=True)
        print(f"[ARENA] Created directory {arena}")

    is_git = (
        subprocess.run(
            ["git", "-C", str(arena), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).returncode
        == 0
    )

    if not is_git:
        subprocess.run(
            ["git", "-C", str(arena), "init"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        print(f"[ARENA] Initialised git repo at {arena}")

    has_commits = (
        subprocess.run(
            ["git", "-C", str(arena), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).returncode
        == 0
    )

    if not has_commits:
        (arena / ".gitkeep").write_text("arena repo\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(arena), "add", ".gitkeep"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        subprocess.run(
            ["git", "-C", str(arena), "commit", "-m", "chore: init arena repo"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        print("[ARENA] Created initial commit")


# ---------------------------------------------------------------------------
# Stale worktree cleanup
# ---------------------------------------------------------------------------


def _cleanup_stale_worktrees(arena: Path) -> None:
    """
    Remove worktrees left behind by interrupted sessions.
    Also removes orphaned workspace directories.
    Safe to call even if no stale worktrees exist.
    """
    result = subprocess.run(
        ["git", "-C", str(arena), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return

    # Parse porcelain output into list of {path, branch} dicts
    worktrees = []
    current: dict = {}
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            if current:
                worktrees.append(current)
            current = {"path": line[len("worktree ") :].strip()}
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].strip()
        elif not line and current:
            worktrees.append(current)
            current = {}
    if current:
        worktrees.append(current)

    arena_resolved = str(arena.resolve()).replace("\\", "/")
    cleaned = 0
    for wt in worktrees:
        wt_path = wt.get("path", "")
        branch = wt.get("branch", "")
        # Skip the main worktree
        if wt_path.replace("\\", "/") == arena_resolved:
            continue
        if "agent/" not in branch:
            continue
        print(f"[CLEANUP] Removing stale worktree: {wt_path}")
        r = subprocess.run(
            ["git", "-C", str(arena), "worktree", "remove", wt_path, "--force"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if r.returncode == 0:
            branch_name = branch.replace("refs/heads/", "")
            subprocess.run(
                ["git", "-C", str(arena), "branch", "-D", branch_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            cleaned += 1
        else:
            print(f"  [CLEANUP] Failed to remove {wt_path}: {(r.stderr or '').strip()[:100]}")

    # Remove orphaned workspace directories not registered as worktrees
    registered_paths = {wt.get("path", "").replace("\\", "/") for wt in worktrees}
    try:
        from orchestrator.workspace_manager import WORKSPACE_BASE

        for wt_dir in sorted(WORKSPACE_BASE.iterdir()):
            if not wt_dir.is_dir() or not wt_dir.name.startswith("arena-"):
                continue
            wt_str = str(wt_dir).replace("\\", "/")
            if wt_str not in registered_paths:
                print(f"[CLEANUP] Removing orphaned workspace dir: {wt_dir}")
                shutil.rmtree(wt_dir, ignore_errors=True)
    except Exception:
        pass

    if cleaned:
        print(f"[CLEANUP] Removed {cleaned} stale worktree(s)")


# ---------------------------------------------------------------------------
# Credit guard
# ---------------------------------------------------------------------------


def _cumulative_spend() -> float:
    """Sum all recorded spend from previous arena sessions."""
    if not METRICS_FILE.exists():
        return 0.0
    total = 0.0
    try:
        with open(METRICS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    with contextlib.suppress(json.JSONDecodeError):
                        total += json.loads(line).get("spend_usd", 0.0)
    except OSError:
        pass
    return total


def _credit_check(usage_before: float) -> None:
    """
    Abort if we are over budget. Two checks:
      1. Cumulative arena spend from metrics log >= SPEND_CAP_USD
      2. OpenRouter remaining balance < CREDIT_FLOOR_USD (only when a limit is set)
    """
    cum_spend = _cumulative_spend()
    if cum_spend >= SPEND_CAP_USD:
        print(
            f"\n[CREDIT GUARD] Cumulative arena spend ${cum_spend:.4f} >= "
            f"cap ${SPEND_CAP_USD:.2f} — aborting."
        )
        sys.exit(1)

    from providers.openrouter_credits import fetch_credits

    info = fetch_credits()
    if info is not None:
        if info.remaining < CREDIT_FLOOR_USD:
            print(
                f"\n[CREDIT GUARD] Balance ${info.remaining:.2f} < "
                f"floor ${CREDIT_FLOOR_USD:.2f} — aborting."
            )
            sys.exit(1)
        print(
            f"[CREDIT] Balance: used ${info.total_usage:.4f}, remaining ${info.remaining:.2f} "
            f"of ${info.total_credits:.2f}  |  "
            f"Arena cumulative: ${cum_spend:.4f} / ${SPEND_CAP_USD:.2f} cap"
        )


# ---------------------------------------------------------------------------
# agent_state.json monitor
# ---------------------------------------------------------------------------


async def _monitor_state(stop_event: asyncio.Event) -> None:
    """
    Poll agent_state.json every STATE_POLL_INTERVAL seconds.
    Print a human-readable summary whenever the state changes.
    Highlights pending approvals and currently-running agents.
    """
    prev_snapshot = None
    while True:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=STATE_POLL_INTERVAL)
            break  # stop_event set
        except asyncio.TimeoutError:
            pass

        try:
            raw = STATE_FILE.read_text(encoding="utf-8").strip() if STATE_FILE.exists() else "{}"
        except OSError:
            continue

        if raw == prev_snapshot:
            continue
        prev_snapshot = raw

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue

        if not parsed:
            print("[STATE] (empty — pipeline completed or not yet started)")
            continue

        parts = []
        for sid, sdata in parsed.items():
            completed = sdata.get("completed_agents", [])
            running = [
                k.replace("current_task_", "") for k in sdata if k.startswith("current_task_")
            ]
            pending_approvals = [
                k.replace("pending_approval_", "")
                for k, v in sdata.items()
                if k.startswith("pending_approval_") and v
            ]
            workspace = sdata.get("workspace_root", "?")

            summary = [f"session={sid[:14]}"]
            if workspace and workspace != "?":
                summary.append(f"ws=...{str(workspace)[-20:]}")
            if completed:
                summary.append(f"done=[{', '.join(completed)}]")
            if running:
                summary.append(f"RUNNING=[{', '.join(running)}]")
            if pending_approvals:
                summary.append(f"*** APPROVAL PENDING: {', '.join(pending_approvals)} ***")
            parts.append(" ".join(summary))

        print(f"\n[STATE] {' | '.join(parts)}")


# ---------------------------------------------------------------------------
# Approval gate for arena
# ---------------------------------------------------------------------------


class ArenaApprovalGate:
    """
    Approval gate for arena experiments.

    Every approval request is printed exactly as a human would see it via Telegram
    (including the APPROVE/DENY token line) so message quality can be evaluated.

    Decisions:
      - git_commit / git_push / aws_deploy → always denied
      - Everything else → auto-approved (arena is our playground)
    """

    def __init__(self, state_store, approve_all: bool = False):
        from orchestrator.approval_gate import ApprovalGate

        self._gate = ApprovalGate(state_store=state_store)
        self._approve_all = approve_all
        self.decisions: list[dict] = []

    async def request_approval(self, agent: str, tool: str, tool_input: dict, session_id: str):
        import uuid

        token = uuid.uuid4().hex[:8].upper()
        detail_str = str(tool_input)[:300]
        decision = "auto-deny" if tool in _ALWAYS_DENY else "auto-approve"

        # Print the approval request in the exact format a human sees via CCL
        msg = (
            f"APPROVAL NEEDED\n"
            f"Session: {session_id}\n"
            f"Agent:   {agent}\n"
            f"Action:  {tool}\n"
            f"Detail:  {detail_str}\n\n"
            f"Reply:   APPROVE {token}\n"
            f"      or DENY {token}"
        )
        print(f"\n{'─' * 60}")
        print(msg)

        approved = tool not in _ALWAYS_DENY
        result_label = "AUTO-APPROVE" if approved else "AUTO-DENY"
        print(f"[GATE] {result_label}: {agent}/{tool}")
        print("─" * 60)

        self.decisions.append({"agent": agent, "tool": tool, "decision": decision, "token": token})
        return approved

    # Proxy interface expected by agent_runner
    def set_whatsapp_client(self, client):
        self._gate.set_whatsapp_client(client)

    @property
    def _whatsapp(self):
        return self._gate._whatsapp


# ---------------------------------------------------------------------------
# CCL notify wrapper
# ---------------------------------------------------------------------------


def _make_ccl_notify(conv_client, notifications: list):
    """
    Return an async notify_fn that routes messages through the CCL outbound
    humanizer (if conv_client is set). Falls back to plain print on failure.

    The CCL humanizer calls a cheap free LLM to rewrite the raw pipeline status
    into natural-sounding prose — the same path taken on the Telegram channel.
    """

    async def notify(text: str, media_path: str = None):
        notifications.append(text)
        if media_path:
            print(f"\n  [BOT→MEDIA] {media_path}")
            print(f"  [CAPTION] {text[:200]}")
            return

        if conv_client is not None:
            # Route through CCL; MockTelegramClient prints the humanized result
            await conv_client.send_message(text, to="arena_user")
        else:
            print(f"\n  [BOT→USER] {text[:300]}")

    return notify


# ---------------------------------------------------------------------------
# Single session driver
# ---------------------------------------------------------------------------


async def run_session(
    task: str,
    session_id: str,
    approve_all: bool,
    use_ccl: bool,
) -> dict:
    from orchestrator.agent_runner import AgentRunner
    from orchestrator.session_metrics import MetricsTracker
    from orchestrator.state_store import StateStore
    from orchestrator.task_planner import TaskPlanner
    from orchestrator.workspace_manager import WorkspaceManager
    from providers.openrouter_credits import fetch_credits

    _ensure_arena_ready(ARENA_PATH)

    # Snapshot usage before the run
    info_before = fetch_credits()
    usage_before = info_before.total_usage if info_before else 0.0
    _credit_check(usage_before)

    # Show recent session context
    try:
        from orchestrator.memory import format_context_for_agent, get_pass_rate

        context = format_context_for_agent(recent=5, workspace=str(ARENA_PATH))
        if context:
            print(context)
        passes, total = get_pass_rate(recent=20)
        if total > 0:
            print(
                f"[MEMORY] Pass rate: {passes}/{total} ({100 * passes // total}%) "
                f"over last {total} sessions\n"
            )
    except Exception:
        pass

    print(f"\n{'=' * 66}")
    print(f"TASK    : {task}")
    print(f"SESSION : {session_id}")
    print(f"ARENA   : {ARENA_PATH}")
    print(f"{'=' * 66}\n")

    # Set up CCL if enabled
    conv_client = None
    if use_ccl:
        from bridge.conversational_layer import ConversationalClient
        from bridge.mock_telegram import MockTelegramClient
        from bridge.user_prefs import UserPrefs

        inner_client = MockTelegramClient()
        prefs = UserPrefs()
        # Pre-configure arena_user so CCL knows to humanize in conversational mode
        prefs.update(
            "arena_user",
            greeted=True,
            mode="conversational",
            default_workspace=str(ARENA_PATH),
        )
        conv_client = ConversationalClient(inner_client, prefs)
        print("[CCL] Conversational humanizer active — output rewritten by free LLM\n")

    notifications: list[str] = []
    notify = _make_ccl_notify(conv_client, notifications)

    state = StateStore()
    gate_wrapper = ArenaApprovalGate(state_store=state, approve_all=approve_all)

    # Patch AgentRunner to intercept gate.request_approval with arena version.
    # Parameter names must match the parent signature exactly (keyword-argument safe).
    class _PatchedRunner(AgentRunner):
        async def run_agent(self, agent_name, agent_config, task, session_id, chain_override=None):
            self.gate.request_approval = gate_wrapper.request_approval
            return await super().run_agent(
                agent_name, agent_config, task, session_id, chain_override
            )

    wm = WorkspaceManager()
    runner = _PatchedRunner(
        state_store=state,
        approval_gate=gate_wrapper._gate,
        workspace_manager=wm,
    )

    # Plan
    print("[PLANNER] Decomposing task...")
    t0 = time.time()
    planner = TaskPlanner()
    tasks = planner.plan(task, phase=1)
    print(f"[PLANNER] {time.time() - t0:.1f}s — plan:")
    for t in tasks:
        print(f"  {t['agent']:10s}  {t['description'][:80]}")

    # Clear any stale state from previous sessions with this ID
    state.clear_session(session_id)

    # Set up arena workspace (git worktree)
    print(f"\n[WORKSPACE] Setting up worktree for {ARENA_PATH}...")
    workspace_root = wm.setup(session_id, str(ARENA_PATH))
    print(f"[WORKSPACE] Ready: {workspace_root}\n")

    # Metrics
    tracker = MetricsTracker()
    tracker.start(session_id, task, str(workspace_root), usage_before=usage_before)

    # Start state monitor as a background task
    stop_monitor = asyncio.Event()
    monitor_task = asyncio.create_task(_monitor_state(stop_monitor))

    # Execute pipeline — teardown always runs even on exception
    results = {}
    try:
        print("[RUNNER] Starting pipeline...\n")
        results = await runner.execute_task_list(
            tasks=tasks,
            session_id=session_id,
            notify_fn=notify,
            workspace_root=workspace_root,
        )
    finally:
        stop_monitor.set()
        try:
            await asyncio.wait_for(monitor_task, timeout=2.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            monitor_task.cancel()
        # Always tear down the worktree to avoid orphaned workspace dirs
        wm.teardown(session_id)
        print("\n[WORKSPACE] Worktree removed")

    # Finish metrics
    info_after = fetch_credits()
    usage_after = info_after.total_usage if info_after else usage_before
    report = tracker.finish(results, usage_after=usage_after)

    # Print report
    print(f"\n{report.summary()}")

    # Notifications summary (raw vs humanized)
    print(f"\nPIPELINE NOTIFICATIONS ({len(notifications)} messages):")
    for i, n in enumerate(notifications, 1):
        preview = n.replace("\n", " ")[:120]
        print(f"  {i:2d}. {preview!r}")

    # Gate decisions
    auto_approved = sum(1 for d in gate_wrapper.decisions if d["decision"] == "auto-approve")
    auto_denied = sum(1 for d in gate_wrapper.decisions if d["decision"] == "auto-deny")
    print(f"\nAPPROVAL GATE: {auto_approved} auto-approved, {auto_denied} auto-denied")

    METRICS_FILE.parent.mkdir(parents=True, exist_ok=True)
    report.save(str(METRICS_FILE))

    # Record to persistent memory
    try:
        from orchestrator.memory import record_session

        outcome = (
            "pass"
            if report.verdict == "PASS"
            else "fail"
            if report.verdict == "FAIL"
            else "partial"
            if report.agents
            else "error"
        )
        record_session(
            session_id=session_id,
            task=task,
            workspace=str(ARENA_PATH),
            outcome=outcome,
            agents_run=list(report.agents.keys()),
            models_used=report.providers_used,
            verdict=report.verdict,
            spend_usd=report.spend_usd,
        )
        print(f"[MEMORY] Session recorded ({outcome})")
    except Exception as exc:
        print(f"[MEMORY] Could not record session: {exc}")

    new_cum = _cumulative_spend()
    print(
        f"\n[CREDIT] This session: ${report.spend_usd:.4f}  |  "
        f"Arena total: ${new_cum:.4f} / ${SPEND_CAP_USD:.2f}"
    )

    return {
        "session_id": session_id,
        "task": task[:80],
        "verdict": report.verdict,
        "spend_usd": report.spend_usd,
        "agents_run": list(report.agents.keys()),
        "notifications": notifications,
        "gate_decisions": gate_wrapper.decisions,
    }


# ---------------------------------------------------------------------------
# Multi-session experiment loop + report
# ---------------------------------------------------------------------------


async def run_experiment(
    tasks: list[str],
    base_session_id: str,
    approve_all: bool,
    use_ccl: bool,
) -> None:
    """Run the given tasks sequentially and print a comparison report."""
    _ensure_arena_ready(ARENA_PATH)
    _cleanup_stale_worktrees(ARENA_PATH)

    # Wipe the state file so the monitor shows clean state for this experiment.
    # Stale entries from interrupted previous sessions otherwise pollute the view.
    if STATE_FILE.exists():
        try:
            STATE_FILE.write_text("{}", encoding="utf-8")
            print("[STATE] Cleared stale state from previous sessions")
        except OSError:
            pass

    session_results = []
    for idx, task in enumerate(tasks, 1):
        session_id = f"{base_session_id}-{idx}"
        print(f"\n{'#' * 66}")
        print(f"# EXPERIMENT {idx}/{len(tasks)}")
        print(f"{'#' * 66}")
        try:
            result = await run_session(
                task=task,
                session_id=session_id,
                approve_all=approve_all,
                use_ccl=use_ccl,
            )
            session_results.append(result)
        except SystemExit:
            print(f"\n[ABORT] Session {session_id} aborted (credit guard).")
            break
        except Exception as exc:
            print(f"\n[ERROR] Session {session_id} failed: {exc}")
            session_results.append(
                {"session_id": session_id, "task": task[:80], "verdict": "ERROR", "spend_usd": 0.0}
            )

    # Print comparison report
    print(f"\n\n{'=' * 66}")
    print("EXPERIMENT REPORT")
    print(f"{'=' * 66}")
    print(f"{'Session':<22} {'Verdict':<14} {'Spend':>8}  Task")
    print("-" * 66)
    for r in session_results:
        sid = r["session_id"][:20]
        verdict = (r.get("verdict") or "—")[:12]
        spend = f"${r.get('spend_usd', 0.0):.4f}"
        task_preview = r.get("task", "?")[:40]
        print(f"{sid:<22} {verdict:<14} {spend:>8}  {task_preview}")

    total_spend = sum(r.get("spend_usd", 0.0) for r in session_results)
    print(f"\nTotal sessions: {len(session_results)}")
    print(f"Total spend:    ${total_spend:.4f}")
    passes = sum(1 for r in session_results if (r.get("verdict") or "").upper() == "PASS")
    print(f"Pass rate:      {passes}/{len(session_results)}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args():
    parser = argparse.ArgumentParser(
        description="Run arena experiment sessions through the harness"
    )
    parser.add_argument(
        "--session-id",
        default=None,
        help="Base session ID prefix (default: arena-<timestamp>)",
    )
    parser.add_argument(
        "--approve-all",
        action="store_true",
        help="Auto-approve all tools including commits (use with care)",
    )
    parser.add_argument(
        "--no-ccl",
        action="store_true",
        help="Disable CCL outbound humanization (raw messages only)",
    )
    parser.add_argument(
        "--task",
        nargs="+",
        help="Override experiment tasks (space-separated quoted strings)",
    )
    return parser.parse_args()


def main():
    args = _parse_args()
    base_sid = args.session_id or f"arena-{int(time.time())}"
    use_ccl = not args.no_ccl
    tasks = args.task if args.task else EXPERIMENT_TASKS

    asyncio.run(
        run_experiment(
            tasks=tasks,
            base_session_id=base_sid,
            approve_all=args.approve_all,
            use_ccl=use_ccl,
        )
    )


if __name__ == "__main__":
    main()
