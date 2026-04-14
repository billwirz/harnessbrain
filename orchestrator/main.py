"""
orchestrator/main.py

Entry point for the agent coding pyramid harness.

Usage:
  python3 orchestrator/main.py serve              # Start Telegram bot (polling)
  python3 orchestrator/main.py review --branch X  # Manual review trigger
  python3 orchestrator/main.py deploy staging      # Manual deploy trigger (Phase 2+)
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

# Reconfigure stdout/stderr before any output (CLAUDE.md ENTRYPOINT_STDOUT rule).
# Prevents UnicodeEncodeError on Windows cp1252 when agent output contains emoji/arrows.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Ensure the project root is on sys.path so `orchestrator` and `bridge` are importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def _build_runner(mock: bool = False, notify_client=None):
    """
    Build and return an AgentRunner.

    Args:
        mock:           If True, skip Telegram client setup entirely.
        notify_client:  Pre-built client to attach to the approval gate.
                        When None and mock=False, falls back to a bare TelegramClient
                        (used by CLI sub-commands that bypass serve()).
    """
    from orchestrator.agent_runner import AgentRunner
    from orchestrator.approval_gate import ApprovalGate
    from orchestrator.state_store import StateStore

    state = StateStore()
    gate = ApprovalGate(state_store=state)

    if notify_client is not None:
        gate.set_whatsapp_client(notify_client)
    elif not mock:
        # CLI path (review, deploy, credits) — no CCL needed
        from bridge.telegram_client import TelegramClient

        try:
            gate.set_whatsapp_client(TelegramClient())
        except Exception as e:
            logger.warning("Telegram client not configured (%s) — approvals will log only", e)

    return AgentRunner(state_store=state, approval_gate=gate)


async def _recover_pending_approvals(runner):
    """Re-send approval requests that were pending when the process last died."""
    for session_id, session_data in runner.state._state.items():
        for key, value in list(session_data.items()):
            if key.startswith("pending_approval_") and value:
                token = key[len("pending_approval_") :]
                logger.info("Recovering stale approval token %s for session %s", token, session_id)
                if runner.gate._whatsapp:
                    await runner.gate._whatsapp.send_message(
                        f"[RESTART RECOVERY]\n{value['message']}"
                    )


async def _notify_interrupted_sessions(runner):
    """Notify about sessions that have unfinished tasks from a previous run."""
    for session_id, session_data in runner.state._state.items():
        tasks = session_data.get("task_queue")
        if not tasks:
            continue
        completed = session_data.get("completed_agents") or []
        remaining = [t["agent"] for t in tasks if t["agent"] not in completed]
        if not remaining:
            continue
        logger.info("Session %s has interrupted task(s): %s", session_id, remaining)
        if runner.gate._whatsapp:
            await runner.gate._whatsapp.send_message(
                f"[RESTART] Interrupted session found.\n"
                f"Remaining agents: {', '.join(remaining)}\n"
                f"Send 'Continue' to resume."
            )


async def _log_openrouter_credits(notify_fn=None):
    """Fetch and log OpenRouter credit balance. Optionally send a low-balance warning."""
    from providers.openrouter_credits import fetch_credits, format_credit_summary

    info = fetch_credits()
    summary = format_credit_summary(info)
    logger.info(summary)
    if info is not None and info.is_low and notify_fn is not None:
        await notify_fn(f"WARNING: {summary}")


async def serve(mock: bool = False):
    from bridge.conversational_layer import ConversationalClient, ConversationalLayer
    from bridge.router import Router
    from bridge.user_prefs import UserPrefs
    from orchestrator.task_planner import TaskPlanner

    planner = TaskPlanner()
    prefs = UserPrefs()

    if mock:
        from bridge.mock_telegram import ConsoleTelegramBot, MockTelegramClient

        inner_client = MockTelegramClient()
        conv_client = ConversationalClient(inner_client, prefs)
        runner = _build_runner(mock=True, notify_client=conv_client)
        router = Router(runner=runner, planner=planner, telegram_client=conv_client)
        conv_layer = ConversationalLayer(
            router=router, prefs=prefs, conv_client=conv_client, gate=runner.gate
        )
        bot = ConsoleTelegramBot(router=conv_layer)
        logger.info("Starting in console (mock) mode — no Telegram credentials needed.")
    else:
        from bridge.bot import TelegramBot
        from bridge.telegram_client import TelegramClient

        try:
            inner_client = TelegramClient()
            admin_chat_id = inner_client.admin_chat_id
        except Exception as e:
            logger.warning("Telegram client not configured (%s) — CCL will use no admin_chat_id", e)
            inner_client = None
            admin_chat_id = None
        conv_client = ConversationalClient(inner_client, prefs, admin_chat_id=admin_chat_id)
        runner = _build_runner(mock=False, notify_client=conv_client)
        router = Router(runner=runner, planner=planner, telegram_client=conv_client)
        conv_layer = ConversationalLayer(
            router=router, prefs=prefs, conv_client=conv_client, gate=runner.gate
        )
        bot = TelegramBot(router=conv_layer, admin_chat_id=admin_chat_id)
        logger.info("Starting Telegram bot (polling) with Conversational Command Layer…")

    await _recover_pending_approvals(runner)
    await _notify_interrupted_sessions(runner)

    # Log OpenRouter credit balance at startup; warn to Telegram if low
    notify_fn = runner.gate._whatsapp.send_message if runner.gate._whatsapp else None
    await _log_openrouter_credits(notify_fn=notify_fn)

    await bot.start()


async def cli(command: str, args: list):
    runner = _build_runner()
    await runner.run_cli_command(command, args)


def _cmd_stats(args: list) -> None:
    """Print a summary of recent session outcomes from persistent memory."""
    try:
        n = int(args[0]) if args and args[0].isdigit() else 20
    except (ValueError, IndexError):
        n = 20

    from orchestrator.memory import get_pass_rate, load_recent_sessions

    sessions = load_recent_sessions(n)
    passes, total = get_pass_rate(n)

    if not sessions:
        print("No sessions recorded yet.")
        print("Sessions are recorded automatically when tasks run via Telegram or arena.")
        return

    print(
        f"\nLast {len(sessions)} sessions  —  pass rate: {passes}/{total}"
        + (f" ({100 * passes // total}%)" if total else "")
    )
    print()
    print(f"{'Date':<12} {'Outcome':<9} {'Verdict':<15} {'Models':<35} Task")
    print("-" * 105)
    for s in sessions:
        ts = (s.get("ts") or "?")[:10]
        outcome = (s.get("outcome") or "?")[:8]
        verdict = (s.get("verdict") or "-")[:14]
        models_raw = s.get("models") or []
        model_str = ", ".join(m.split("/")[-1] for m in models_raw)[:34]
        task = (s.get("task") or "?")[:48]
        print(f"{ts:<12} {outcome:<9} {verdict:<15} {model_str:<35} {task}")
    print()


def _cmd_note(args: list) -> None:
    """Save a standing instruction that will be injected into every future agent prompt."""
    note = " ".join(args).strip()
    if not note:
        print("Usage: python3 orchestrator/main.py note <instruction text>")
        print("Example: python3 orchestrator/main.py note 'always use pytest fixtures'")
        sys.exit(1)

    from orchestrator.memory import load_standing_instructions, save_standing_instruction

    save_standing_instruction(note)
    print(f"Standing instruction saved: {note!r}")

    current = load_standing_instructions(max_chars=500)
    if current:
        print("\nAll active instructions (injected into every agent prompt):")
        print(current)


def main():
    if len(sys.argv) < 2:
        print(
            "Usage: python3 orchestrator/main.py [serve|review|deploy|stats|credits|note] [args...]"
        )
        sys.exit(1)

    command = sys.argv[1]
    args = sys.argv[2:]

    if command == "serve":
        mock = "--mock" in args or os.environ.get("BRIDGE_MODE") == "console"
        asyncio.run(serve(mock=mock))
    elif command == "credits":
        from providers.openrouter_credits import fetch_credits, format_credit_summary

        info = fetch_credits()
        print(format_credit_summary(info))
        if info is not None:
            print(f"  used:      ${info.total_usage:.4f}")
            print(f"  remaining: ${info.remaining:.2f}")
            print(f"  total:     ${info.total_credits:.2f}")
    elif command == "stats":
        _cmd_stats(args)
    elif command == "note":
        _cmd_note(args)
    else:
        asyncio.run(cli(command, args))


if __name__ == "__main__":
    main()
