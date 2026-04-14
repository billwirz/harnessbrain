"""
orchestrator/agent_runner.py

Core agentic loop. Drives specialist agents to completion using the
providers/ abstraction.

Two escalation mechanisms:

  1. Intra-run (within run_agent):
     Automatically falls back to the next provider in the chain when:
       - ProviderTokenLimitError / ProviderRateLimitError: hard API failure
       - ProviderCapabilityError: model exhausted MAX_ITERATIONS without
         completing, or looped on the same tool call despite a warning

  2. Inter-run (execute_task_list):
     After review completes with VERDICT: FAIL, the feature+test agents are
     re-run from the next level of the capability ladder and review is repeated.
     This continues until PASS, no verdict, or the chain is exhausted.
"""

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

import yaml

from orchestrator.approval_gate import ApprovalGate
from orchestrator.cancellation import CancellationRegistry, CancellationToken
from orchestrator.context_manager import AgentContext, ContextManager
from orchestrator.state_store import StateStore
from orchestrator.workspace_manager import WorkspaceManager
from providers import get_provider
from providers.base import (
    ProviderCapabilityError,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderTokenLimitError,
)
from tools import TOOL_REGISTRY, TOOL_SCHEMAS
from tools.context import WORKSPACE_ROOT

logger = logging.getLogger(__name__)


def _record_session_to_memory(
    session_id: str,
    tasks: list[dict],
    results: dict,
    workspace,
) -> None:
    """
    Persist session outcome to orchestrator/memory.py so future agents have
    context from prior runs targeting the same workspace.

    Called at the end of execute_task_list regardless of success or failure.
    Never raises — memory write failure must not abort a pipeline.
    """
    try:
        from orchestrator.memory import record_session

        # Derive a concise task description from the task list
        task_descriptions = [t.get("description", "") for t in tasks if t.get("description")]
        combined_task = " → ".join(task_descriptions[:3])[:300]
        if not combined_task:
            combined_task = "(no description)"

        # Determine overall outcome from review verdict or agent statuses
        review_result = results.get("review", {})
        review_output = review_result.get("output", "") or ""
        verdict = None
        _verdict_match = re.search(
            r"VERDICT\s*:\s*(PASS|FAIL|NEEDS_CHANGES)", review_output, re.IGNORECASE
        )
        if _verdict_match:
            verdict = _verdict_match.group(1).upper()

        all_statuses = [r.get("status", "") for r in results.values()]
        if verdict == "PASS":
            outcome = "pass"
        elif verdict == "FAIL":
            outcome = "fail"
        elif any(s in ("max_iterations_reached", "all_providers_exhausted") for s in all_statuses):
            outcome = "error"
        elif results:
            outcome = "partial"
        else:
            outcome = "error"

        agents_run = list(results.keys())
        models_used = list({r.get("model_used") for r in results.values() if r.get("model_used")})

        # Capture blocking issues from the review output on FAIL so future
        # runs on this workspace can avoid repeating the same mistakes.
        blocking_issues = _extract_blocking_issues(review_output) if outcome == "fail" else None

        record_session(
            session_id=session_id,
            task=combined_task,
            workspace=str(workspace),
            outcome=outcome,
            agents_run=agents_run,
            models_used=models_used,
            verdict=verdict,
            blocking_issues=blocking_issues or None,
        )
        logger.debug("Session %s recorded to memory (outcome=%s)", session_id, outcome)
    except Exception as exc:
        logger.debug("Memory record failed (non-fatal): %s", exc)


async def _check_openrouter_credits(notify_fn=None) -> None:
    """
    Fetch OpenRouter credit balance and log it.
    If the balance is below the configured threshold, also send a warning
    via notify_fn (if provided). Never raises — monitoring must not interrupt
    the agent loop.
    """
    try:
        from providers.openrouter_credits import fetch_credits, format_credit_summary

        info = fetch_credits()
        if info is None:
            return
        summary = format_credit_summary(info)
        logger.info(summary)
        if info.is_low and notify_fn is not None:
            await notify_fn(f"WARNING: {summary}")
    except Exception as exc:
        logger.debug("Credit check failed (non-fatal): %s", exc)


MAX_ITERATIONS = 20
CONFIG_PATH = os.environ.get("AGENTS_CONFIG", "config/agents.yaml")
RATE_LIMIT_RETRIES = 0  # don't retry same model on 429 — fall through to next
RATE_LIMIT_BACKOFF = [2, 4, 8]  # unused on free tier; kept for paid-tier override
INTER_ITERATION_DELAY = float(os.environ.get("AGENT_ITER_DELAY", "0.5"))

LOOP_DETECTION_THRESHOLD = 3  # same tool+input N times in a row = stuck
LOOP_ESCALATE_AFTER = 2  # raise ProviderCapabilityError after N warnings injected

# Tools that always require human approval before execution
ALWAYS_REQUIRE_APPROVAL = {"git_push", "git_commit", "aws_deploy", "delete_file", "write_file"}

# Tools whose output paths are worth collecting as artifacts (screenshots, written files)
ARTIFACT_TOOLS = {"take_screenshot", "write_file"}

# Agent statuses that mean the agent did not complete its work
TERMINAL_FAILURE_STATUSES = {"max_iterations_reached", "all_providers_exhausted"}

# Review verdict parsing — PASS/FAIL/NEEDS_CHANGES
_VERDICT_RE = re.compile(r"VERDICT\s*:\s*(PASS|FAIL|NEEDS_CHANGES)", re.IGNORECASE)
_BLOCKING_RE = re.compile(
    r"BLOCKING ISSUES\s*:\s*\n(.*?)(?=\nADVISORY|\nSCREENSHOT|\Z)", re.DOTALL | re.IGNORECASE
)

NEEDS_CHANGES_MAX_RETRIES = 2  # how many fix cycles before giving up


_MD_STRIP_RE = re.compile(r"\*{1,3}|_{1,3}|`{1,3}|#{1,6}\s*|^\s*[-|>]+\s*", re.MULTILINE)
_WHITESPACE_RE = re.compile(r"\s+")
# Lines that are structural markdown noise, not content
_SKIP_LINE_RE = re.compile(
    r"^("
    r"files?\s+\w[\w/]*"  # "File changed/created:", "Files changed:", "Files written:"
    r"|#+\s"  # Markdown headers
    r"|```"  # Code fences
    r"|---|==="  # Horizontal rules
    r"|\|"  # Table rows — any line starting with | after MD strip
    r"|.*\|"  # Table rows — any line still containing | after MD strip
    r"|VERDICT\s*:"  # Review verdict lines (already shown in verdict_tag)
    r"|BLOCKING\s+ISSUES"  # Review section headers
    r"|ADVISORY"
    r"|SCREENSHOT"
    r"|\s*$"  # Empty lines
    r")",
    re.IGNORECASE,
)


def _plain_summary(text: str, max_chars: int = 280) -> str:
    """
    Return the first content-bearing sentence from agent output, stripped of markdown.
    Skips structural lines (headers, table separators, code fences, file-list headers,
    review verdict/section headers).

    IMPORTANT: markdown is stripped BEFORE the skip-line check so that patterns like
    files-backslash-s-w correctly match lines like Files changed.
    """
    if not text:
        return ""
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        # Strip markdown first, then decide whether to skip
        plain = _MD_STRIP_RE.sub("", raw)
        plain = _WHITESPACE_RE.sub(" ", plain).strip()
        if len(plain) < 4:  # too short to be meaningful
            continue
        if _SKIP_LINE_RE.match(plain):
            continue
        if len(plain) > max_chars:
            plain = plain[: max_chars - 1] + "…"
        return plain
    # Fallback: strip and truncate entire text
    plain = _MD_STRIP_RE.sub(" ", text)
    plain = _WHITESPACE_RE.sub(" ", plain).strip()
    return plain[: max_chars - 1] + "…" if len(plain) > max_chars else plain


def _parse_verdict(text: str) -> str | None:
    """Return 'pass', 'fail', 'needs_changes', or None if no verdict found in text."""
    m = _VERDICT_RE.search(text or "")
    return m.group(1).lower() if m else None


def _extract_blocking_issues(review_output: str) -> str:
    """Pull BLOCKING ISSUES lines from review output for the fix prompt."""
    m = _BLOCKING_RE.search(review_output or "")
    if not m:
        return ""
    lines = [ln.strip() for ln in m.group(1).splitlines() if ln.strip().startswith("-")]
    return "\n".join(lines)


def _detect_tool_loop(messages: list) -> str | None:
    """
    Return a warning string if the same (tool_name, input) pair appears
    LOOP_DETECTION_THRESHOLD times in the most recent assistant turns.
    Returns None if no loop is detected.
    """
    recent_calls = []
    window = messages[-(LOOP_DETECTION_THRESHOLD * 2 + 2) :]
    for msg in window:
        if msg["role"] == "assistant":
            for block in msg.get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    key = (block["name"], json.dumps(block.get("input", {}), sort_keys=True))
                    recent_calls.append(key)
    if len(recent_calls) < LOOP_DETECTION_THRESHOLD:
        return None
    last_n = recent_calls[-LOOP_DETECTION_THRESHOLD:]
    if len(set(last_n)) == 1:
        tool_name = last_n[0][0]
        return (
            f"LOOP DETECTED: You have called '{tool_name}' with the same input "
            f"{LOOP_DETECTION_THRESHOLD} times without making progress. "
            f"The tool is working correctly — you must stop calling it and use a "
            f"different approach. Read the output you already received and proceed from there."
        )
    return None


_DISPATCHER_SYSTEM = """You are a tool-call parameter extractor.

A language model wanted to call a tool but provided empty or incomplete arguments.
Your job: read the conversation and determine the correct parameter values.

Output ONLY a valid JSON object — the arguments for the tool call.
No markdown fences, no prose, no explanation. Just the JSON object.

If you cannot determine a required parameter, use an empty string "" as a placeholder.
"""


def _schema_for_tool(tool_name: str, tool_schemas: list) -> dict:
    """Return the input_schema for the named tool, or {} if not found."""
    for s in tool_schemas:
        if s.get("name") == tool_name:
            return s.get("input_schema", {})
    return {}


def _tool_needs_params(tool_name: str, tool_schemas: list) -> bool:
    """Return True if the tool has at least one required or defined parameter."""
    schema = _schema_for_tool(tool_name, tool_schemas)
    props = schema.get("properties", {})
    return bool(props)


def _is_malformed_tool_call(tc, tool_schemas: list) -> bool:
    """
    Return True if tc.input is empty but the tool schema requires parameters.
    Empty inputs on parameterless tools (e.g. git_status) are NOT malformed.
    """
    if tc.input:
        return False
    return _tool_needs_params(tc.name, tool_schemas)


def _repair_context(messages: list) -> list:
    """
    Remove dangling tool_use blocks from the context before sending to the API.

    A dangling tool_use is an assistant message with tool_use blocks that is not
    immediately followed by a user message with the corresponding tool_result.
    These arise when:
      - The agent hits max_iterations mid-tool-call and we raise ProviderCapabilityError
        while the TOOL BUDGET EXHAUSTED path left a modified assistant message that was
        then followed by another provider call
      - Token-limit trimming slices a tool_use/tool_result pair
      - Any other context corruption

    Strategy: scan the list and drop any assistant message whose tool_use IDs are not
    answered by the immediately following user message's tool_result IDs.
    Also ensure the first message is a user text message (not a tool_result), since
    tools results without preceding tool_use would also cause a 400.
    """
    repaired = list(messages)

    # Pass 1: remove assistant tool_use messages with no following tool_result
    i = 0
    while i < len(repaired):
        msg = repaired[i]
        if msg.get("role") != "assistant":
            i += 1
            continue
        content = msg.get("content") or []
        tu_ids = {b["id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_use"}
        if not tu_ids:
            i += 1
            continue

        # Check the NEXT message for matching tool_results
        next_msg = repaired[i + 1] if i + 1 < len(repaired) else None
        if next_msg is None or next_msg.get("role") != "user":
            # No following message or not a user message — dangling
            logger.warning("Repairing context: removing dangling tool_use at index %d", i)
            repaired.pop(i)
            continue

        next_content = next_msg.get("content") or []
        tr_ids = {
            b.get("tool_use_id")
            for b in next_content
            if isinstance(b, dict) and b.get("type") == "tool_result"
        }
        if not tu_ids.issubset(tr_ids):
            # Tool IDs not answered — remove both the tool_use message and the partial result
            logger.warning(
                "Repairing context: removing unmatched tool_use at index %d "
                "(tool_ids=%s, result_ids=%s)",
                i,
                tu_ids,
                tr_ids,
            )
            repaired.pop(i)  # assistant message
            if i < len(repaired) and repaired[i].get("role") == "user":
                next_content_types = {
                    b.get("type") for b in (repaired[i].get("content") or []) if isinstance(b, dict)
                }
                if next_content_types == {"tool_result"}:
                    repaired.pop(i)  # orphaned tool_result user message too
            continue
        i += 1

    # Pass 2: strip leading user messages that contain only tool_results
    while repaired and repaired[0].get("role") == "user":
        content = repaired[0].get("content") or []
        types = {b.get("type") for b in content if isinstance(b, dict)}
        if types == {"tool_result"}:
            logger.warning("Repairing context: removing orphaned tool_result at head")
            repaired.pop(0)
        else:
            break

    return repaired


def _trim_messages_for_api(messages: list, max_tool_result_chars: int = 3000) -> list:
    """
    Return a copy of the message list with tool_result content truncated to
    max_tool_result_chars. Keeps the full messages intact in context storage —
    only the copy sent to the API is trimmed. This significantly reduces input
    token count for long-running agents that accumulate large file/shell outputs.
    """
    trimmed = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            trimmed.append(msg)
            continue
        new_blocks = []
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and isinstance(block.get("content"), str)
                and len(block["content"]) > max_tool_result_chars
            ):
                block = {
                    **block,
                    "content": block["content"][:max_tool_result_chars] + " ...[truncated]",
                }
            new_blocks.append(block)
        trimmed.append({**msg, "content": new_blocks})
    return trimmed


async def _complete_with_retry(
    provider, *, model, system, messages, tools, max_tokens, temperature
) -> ProviderResponse:
    # Per-model cooldown check: honour a cooldown set after a previous 429 on this
    # model (OpenRouterProvider.get_model_wait).  Sleep asynchronously rather than
    # blocking the event loop.
    if hasattr(provider, "get_model_wait"):
        wait = provider.get_model_wait(model)
        if wait > 0:
            logger.info(
                "Model %r in cooldown — sleeping %.1fs before request",
                model,
                wait,
            )
            await asyncio.sleep(wait)

    # Legacy token-budget check (non-OpenRouter providers).
    if hasattr(provider, "get_wait_seconds"):
        wait = provider.get_wait_seconds()
        if wait > 0:
            logger.info(
                "Token budget low on %s — sleeping %.1fs before next request",
                provider.name,
                wait,
            )
            await asyncio.sleep(wait)

    for attempt in range(RATE_LIMIT_RETRIES + 1):
        logger.debug(
            "Provider request: provider=%s model=%s messages=%d tools=%d attempt=%d",
            provider.name,
            model,
            len(messages),
            len(tools),
            attempt,
        )
        try:
            response = provider.complete(
                model=model,
                system=system,
                messages=messages,
                tools=tools,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            logger.debug(
                "Provider response: stop_reason=%s text_preview=%s tool_calls=%d",
                response.stop_reason,
                response.text[:200] if response.text else "",
                len(response.tool_calls),
            )
            return response
        except ProviderRateLimitError:
            if attempt >= RATE_LIMIT_RETRIES:
                raise
            wait = RATE_LIMIT_BACKOFF[attempt]
            logger.warning(
                "Rate limit hit (attempt %d/%d) — retrying in %ds",
                attempt + 1,
                RATE_LIMIT_RETRIES,
                wait,
            )
            await asyncio.sleep(wait)

    # Unreachable: loop always returns on success or re-raises after final attempt.
    raise RuntimeError("retry loop exited without returning or raising")  # pragma: no cover


def _load_agent_configs() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)["agents"]


def _build_full_chain(agent_name: str) -> list[str]:
    """Return the complete ordered provider/model list for an agent."""
    from config.models_loader import get_chain

    return get_chain(agent_name)


class AgentRunner:
    def __init__(
        self,
        state_store: StateStore,
        approval_gate: ApprovalGate,
        workspace_manager: WorkspaceManager | None = None,
    ):
        self.state = state_store
        self.gate = approval_gate
        self.contexts = ContextManager()
        self.workspaces = workspace_manager or WorkspaceManager()
        self.cancellations = CancellationRegistry()
        self._agent_configs = _load_agent_configs()

    async def execute_task_list(
        self,
        tasks: list[dict],
        session_id: str,
        notify_fn: Callable[[str, str | None], Awaitable[None]],
        workspace_root: Path | None = None,
    ):
        """
        Execute an ordered list of tasks with capability-ladder escalation.

        Core pipeline (feature → test → review) is wrapped in an escalation
        loop: if review returns VERDICT: FAIL, feature+test are re-run from the
        next level of the capability chain and review is repeated.

        Devops tasks run after the core pipeline succeeds and are never re-run
        by the escalation logic.
        """
        self.state.set(session_id, "task_queue", tasks)
        completed: set = set(self.state.get(session_id, "completed_agents") or [])

        # Create a cancellation token for this session.  The router sets it
        # when the user sends CANCEL; the agentic loop checks it each iteration.
        _cancel_token = self.cancellations.create(session_id)

        # Resolve workspace root for this session.
        # workspace_root is set by the router when the user targets an external repo.
        # Falls back to the default WORKSPACE_ROOT (the harness directory) if not set.
        if workspace_root is not None:
            self.state.set(session_id, "workspace_root", str(workspace_root))
            _ws_token = WORKSPACE_ROOT.set(workspace_root)
            logger.info("Session %s workspace: %s", session_id, workspace_root)
        else:
            _ws_token = None

        core_tasks = [t for t in tasks if t["agent"] not in ("devops", "architect")]
        devops_tasks = [t for t in tasks if t["agent"] == "devops"]

        # Run the architect agent once before the escalation loop.
        # It reads the codebase and produces an IMPLEMENTATION PLAN that is
        # prepended to each feature task description, saving orientation tool calls.
        architect_plan = await self._run_architect(
            tasks=core_tasks,
            session_id=session_id,
            notify_fn=notify_fn,
        )
        if architect_plan:
            # Inject plan into all feature task descriptions so the agent
            # starts from a known implementation approach instead of exploring.
            for i, task in enumerate(core_tasks):
                if task["agent"] == "feature":
                    core_tasks[i] = {
                        **task,
                        "_base_description": task["description"],
                        "description": architect_plan + "\n\n" + task["description"],
                    }

        # Capability chain for feature/test — used to compute escalation slices
        full_feat_chain = _build_full_chain("feature")

        results = {}
        all_complete = True
        pipeline_failed = False

        # Two-dimensional escalation:
        #   escalation_level — which capability tier (FAIL triggers increment)
        #   needs_changes_retries — fix attempts at same tier (NEEDS_CHANGES triggers increment)
        escalation_level = 0
        needs_changes_retries = 0

        while escalation_level < len(full_feat_chain):
            if escalation_level > 0 and needs_changes_retries == 0:
                # FAIL escalation: notify and reset all three agents
                next_provider = full_feat_chain[escalation_level].split("/")[-1]
                await notify_fn(
                    f"Review: FAIL — re-running feature+test at higher capability "
                    f"(level {escalation_level}: {next_provider})"
                )
                for agent in ("feature", "test", "review"):
                    completed.discard(agent)
                    self.state.set(session_id, "completed_agents", list(completed))
                    self.contexts._contexts.pop(f"{session_id}:{agent}", None)

            # Slice the capability chain for feature/test at this escalation level
            chain_slice = full_feat_chain[escalation_level:]

            pipeline_failed = False
            for task in core_tasks:
                agent_name = task["agent"]

                # Check for user-requested cancellation between agents
                if _cancel_token.is_cancelled:
                    await notify_fn(f"Task cancelled ({_cancel_token.reason}) — stopping pipeline.")
                    all_complete = False
                    pipeline_failed = True
                    break

                if agent_name in completed:
                    logger.info("Skipping already-completed agent %s", agent_name)
                    continue

                config = self._agent_configs.get(agent_name)
                if not config:
                    logger.warning("Unknown agent %r — skipping task", agent_name)
                    continue

                phase = int(os.environ.get("PHASE", "1"))
                if config.get("phase_enabled_from", 1) > phase:
                    await notify_fn(
                        f"Skipping {agent_name} (enabled in Phase {config['phase_enabled_from']})"
                    )
                    continue

                await notify_fn(f"Starting {agent_name}: {task['description'][:100]}")
                self.state.set(session_id, f"current_task_{agent_name}", task)

                # Feature and test use the escalated chain slice; review uses its
                # own config chain (review deliberately skips Mistral).
                agent_override = (
                    chain_slice
                    if agent_name in {"feature", "test"} and escalation_level > 0
                    else None
                )

                result = await self.run_agent(
                    agent_name=agent_name,
                    agent_config=config,
                    task=task,
                    session_id=session_id,
                    chain_override=agent_override,
                )
                results[agent_name] = result
                summary = _plain_summary(result["output"] or "")
                model_tag = ""
                if result.get("model_used"):
                    model_tag = f" [{result['model_used'].split('/')[-1]}]"

                if result["status"] == "cancelled":
                    await notify_fn("Task cancelled mid-run — pipeline stopped.")
                    all_complete = False
                    pipeline_failed = True
                    break

                if result["status"] in TERMINAL_FAILURE_STATUSES:
                    await notify_fn(
                        f"Pipeline aborted: {agent_name} failed ({result['status']}). "
                        f"Downstream tasks cancelled. Send 'Continue' to retry. {summary}"
                    )
                    all_complete = False
                    pipeline_failed = True
                    break

                completed.add(agent_name)
                self.state.set(session_id, "completed_agents", list(completed))

                # Include verdict in review notification
                if agent_name == "review":
                    review_verdict = _parse_verdict(result["output"] or "")
                    verdict_tag = f" — VERDICT: {review_verdict.upper()}" if review_verdict else ""
                    await notify_fn(f"{agent_name} done{model_tag}{verdict_tag}: {summary}")
                else:
                    await notify_fn(f"{agent_name} done{model_tag}: {summary}")

                for artifact in result.get("artifacts", []):
                    if artifact.endswith(".png"):
                        await notify_fn("Screenshot attached:", media_path=artifact)

            if pipeline_failed:
                break

            # Determine next action based on review verdict
            verdict = _parse_verdict(results.get("review", {}).get("output", ""))

            if verdict == "fail":
                if escalation_level >= len(full_feat_chain) - 1:
                    await notify_fn("Review: FAIL at maximum capability level — pipeline complete")
                    break
                escalation_level += 1
                needs_changes_retries = 0
                # Reset agents at top of next loop iteration

            elif verdict == "needs_changes":
                needs_changes_retries += 1
                if needs_changes_retries > NEEDS_CHANGES_MAX_RETRIES:
                    await notify_fn(
                        f"Review: NEEDS_CHANGES after {needs_changes_retries - 1} fix "
                        f"attempt(s) — pipeline complete"
                    )
                    break

                # Extract blocking issues and inject into feature task description
                review_output = results.get("review", {}).get("output", "")
                blocking = _extract_blocking_issues(review_output)
                await notify_fn(
                    f"Review: NEEDS_CHANGES — fix attempt "
                    f"{needs_changes_retries}/{NEEDS_CHANGES_MAX_RETRIES}"
                )
                logger.info(
                    "NEEDS_CHANGES fix attempt %d/%d — blocking issues:\n%s",
                    needs_changes_retries,
                    NEEDS_CHANGES_MAX_RETRIES,
                    blocking,
                )

                # Reset feature, test, review for the fix run.
                # Must clear BOTH the in-memory context AND the state-store checkpoint —
                # otherwise test/review will resume from stale checkpoints from the
                # previous (failed) attempt.
                for agent in ("feature", "test", "review"):
                    completed.discard(agent)
                    self.state.set(session_id, "completed_agents", list(completed))
                    self.state.set(session_id, f"context_checkpoint_{agent}", None)
                    self.contexts._contexts.pop(f"{session_id}:{agent}", None)

                # Inject blocking issues into the feature task description.
                # Also hint that files already exist so the agent skips rediscovery.
                for i, task in enumerate(core_tasks):
                    if task["agent"] == "feature":
                        base_desc = task.get("_base_description", task["description"])
                        fix_hint = (
                            f"\n\nFIX REQUIRED (attempt {needs_changes_retries}/"
                            f"{NEEDS_CHANGES_MAX_RETRIES}) — your implementation already "
                            f"exists in the workspace. Read the existing file(s), fix the "
                            f"following issues, and write the corrected version(s):\n"
                            f"{blocking if blocking else 'See previous review output.'}\n"
                            "Do NOT start over — read and fix the existing code."
                        )
                        core_tasks[i] = {
                            **task,
                            "_base_description": base_desc,
                            "description": base_desc + fix_hint,
                        }
                        break
                # Loop again at same escalation_level

            else:
                break  # PASS or no verdict — done

        # Devops runs after the core pipeline, regardless of escalation outcome
        if not pipeline_failed:
            for task in devops_tasks:
                agent_name = task["agent"]

                if agent_name in completed:
                    logger.info("Skipping already-completed agent %s", agent_name)
                    continue

                config = self._agent_configs.get(agent_name)
                if not config:
                    continue

                phase = int(os.environ.get("PHASE", "1"))
                if config.get("phase_enabled_from", 1) > phase:
                    await notify_fn(
                        f"Skipping {agent_name} (enabled in Phase {config['phase_enabled_from']})"
                    )
                    continue

                await notify_fn(f"Starting {agent_name}: {task['description'][:100]}")
                self.state.set(session_id, f"current_task_{agent_name}", task)

                result = await self.run_agent(
                    agent_name=agent_name,
                    agent_config=config,
                    task=task,
                    session_id=session_id,
                )
                results[agent_name] = result
                summary = _plain_summary(result["output"] or "")
                model_tag = ""
                if result.get("model_used"):
                    model_tag = f" [{result['model_used'].split('/')[-1]}]"

                if result["status"] in TERMINAL_FAILURE_STATUSES:
                    await notify_fn(
                        f"Pipeline aborted: {agent_name} failed ({result['status']}). "
                        f"Downstream tasks cancelled. {summary}"
                    )
                    all_complete = False
                    break

                # Include verdict in review notification
                verdict = _parse_verdict(result["output"] or "")
                if agent_name == "review" and verdict:
                    verdict_tag = f" — VERDICT: {verdict.upper()}"
                else:
                    verdict_tag = ""

                completed.add(agent_name)
                self.state.set(session_id, "completed_agents", list(completed))
                await notify_fn(f"{agent_name} done{model_tag}{verdict_tag}: {summary}")

                for artifact in result.get("artifacts", []):
                    if artifact.endswith(".png"):
                        await notify_fn("Screenshot attached:", media_path=artifact)

        # Clear session state on success. On deliberate failure (pipeline_failed),
        # state is preserved so the user can resume via "Continue".
        # On unhandled exception the state will be stale; arena_drive.py mitigates
        # this by calling state.clear_session() at the *start* of each session.
        if all_complete and not pipeline_failed:
            self.contexts.clear_session(session_id)
            self.state.clear_session(session_id)

        # Restore previous WORKSPACE_ROOT — must happen unconditionally so the next
        # session in the same asyncio task context gets the correct workspace root.
        if _ws_token is not None:
            WORKSPACE_ROOT.reset(_ws_token)

        # Record session to persistent memory so future agents have context
        _record_session_to_memory(session_id, tasks, results, WORKSPACE_ROOT.get())

        # Post-session credit check — log balance; surface low-balance warning via notify_fn
        await _check_openrouter_credits(notify_fn)

        # Release the cancellation token for this session
        self.cancellations.clear(session_id)

        return results

    async def _run_architect(
        self,
        tasks: list[dict],
        session_id: str,
        notify_fn,
    ) -> str | None:
        """
        Run the architect agent once before the main pipeline.

        The architect reads the codebase and outputs an IMPLEMENTATION PLAN.
        The plan is returned as a string (prefixed with the plan header) so
        execute_task_list can prepend it to feature task descriptions.

        Returns None if:
          - ARCHITECT_ENABLED=0 env var is set
          - architect is disabled (not in agent_configs or phase-gated)
          - no feature task exists in tasks
          - architect fails or produces no output
        Never raises.
        """
        if os.environ.get("ARCHITECT_ENABLED", "1") == "0":
            return None

        arch_config = self._agent_configs.get("architect")
        if not arch_config:
            return None

        phase = int(os.environ.get("PHASE", "1"))
        if arch_config.get("phase_enabled_from", 1) > phase:
            return None

        # Only bother if there is a feature task to plan for
        feature_tasks = [t for t in tasks if t.get("agent") == "feature"]
        if not feature_tasks:
            return None

        # Build a combined description for the architect from all feature tasks
        combined = " | ".join(t["description"][:300] for t in feature_tasks)
        arch_task = {"agent": "architect", "description": combined}

        try:
            await notify_fn("Starting architect: analysing codebase for implementation plan")
            result = await self.run_agent(
                agent_name="architect",
                agent_config=arch_config,
                task=arch_task,
                session_id=session_id,
            )
            output = (result.get("output") or "").strip()
            if not output or "IMPLEMENTATION PLAN" not in output:
                logger.info("Architect produced no usable plan (status=%s)", result.get("status"))
                return None

            # Extract just the IMPLEMENTATION PLAN block
            idx = output.find("IMPLEMENTATION PLAN")
            plan_text = output[idx:].strip() if idx >= 0 else output

            await notify_fn(
                f"architect done [{result.get('model_used', '?').split('/')[-1]}]: plan ready"
            )
            logger.info("Architect plan injected (%d chars)", len(plan_text))
            return plan_text

        except Exception as exc:
            logger.warning("Architect agent failed (non-fatal): %s", exc)
            return None

    def _resume_or_create_context(
        self, session_id: str, agent_name: str, task: dict
    ) -> AgentContext:
        checkpoint = self.state.get(session_id, f"context_checkpoint_{agent_name}")
        if checkpoint:
            msgs = checkpoint.get("messages", [])
            first = msgs[0] if msgs else None
            first_is_text = (
                first is not None
                and first.get("role") == "user"
                and isinstance(first.get("content"), str)
            )
            if not first_is_text:
                logger.info(
                    "Discarding checkpoint for agent %s (starts with %s, not a user text message)",
                    agent_name,
                    first.get("role") if first else "nothing",
                )
            elif first["content"] != task["description"]:
                logger.info("Discarding stale checkpoint for agent %s (different task)", agent_name)
            else:
                ctx = AgentContext.from_dict(checkpoint)

                # Trim stuck loops from checkpoint tail
                trimmed = 0
                while len(ctx.messages) >= 2 and _detect_tool_loop(ctx.messages):
                    ctx.messages.pop()
                    ctx.messages.pop()
                    trimmed += 1
                if trimmed:
                    logger.info(
                        "Trimmed %d looping turn(s) from checkpoint for agent %s",
                        trimmed,
                        agent_name,
                    )

                # Trim incomplete tool_use at tail (crash mid-tool)
                while ctx.messages:
                    last = ctx.messages[-1]
                    if last["role"] == "assistant":
                        content = last.get("content", [])
                        has_tool_use = any(
                            b.get("type") == "tool_use" for b in content if isinstance(b, dict)
                        )
                        if has_tool_use:
                            ctx.messages.pop()
                            continue
                    break

                self.contexts._contexts[f"{session_id}:{agent_name}"] = ctx
                logger.info(
                    "Resuming agent %s from checkpoint (%d messages)", agent_name, len(ctx.messages)
                )
                return ctx
        return self.contexts.get_or_create(session_id, agent_name)

    async def run_agent(
        self,
        agent_name: str,
        agent_config: dict,
        task: dict,
        session_id: str,
        chain_override: list[str] | None = None,
    ) -> dict:
        """
        Run a single specialist agent to completion.

        Falls back through the capability chain on:
          - ProviderTokenLimitError / ProviderRateLimitError (trims context first)
          - ProviderCapabilityError (keeps full context — model just isn't capable enough)

        chain_override: if provided, use this ordered list instead of the config chain.
        Used by execute_task_list to start feature/test at an escalated capability level.
        """
        context = self._resume_or_create_context(session_id, agent_name, task)
        system_prompt = self._load_system_prompt(agent_config["system_prompt_file"])
        system_prompt = self._inject_workspace_context(system_prompt)
        tool_schemas = self._build_tool_schemas(agent_config.get("tools_allowed", []))

        if chain_override is not None:
            fallback_chain = chain_override
        else:
            fallback_chain = _build_full_chain(agent_name)

        if not context.messages:
            context.add_user_message(task["description"])
        tool_call_log = []

        # Retrieve the cancellation token for this session (set by router on CANCEL)
        cancel_token = self.cancellations.get(session_id)

        # Two chain passes: pass 0 = first attempt; pass 1 = retry after rate-limit
        # cooldowns expire (get_model_wait in _complete_with_retry sleeps as needed).
        for chain_pass in range(2):
            had_rate_limit = False
            for provider_model in fallback_chain:
                provider_name, model = provider_model.split("/", 1)
                logger.info(
                    "Agent %s using provider=%s model=%s (chain_pass=%d)",
                    agent_name,
                    provider_name,
                    model,
                    chain_pass,
                )

                try:
                    result = await self._run_agentic_loop(
                        agent_name=agent_name,
                        agent_config=agent_config,
                        context=context,
                        provider_name=provider_name,
                        model=model,
                        system_prompt=system_prompt,
                        tool_schemas=tool_schemas,
                        tool_call_log=tool_call_log,
                        session_id=session_id,
                        cancel_token=cancel_token,
                    )
                    return result

                except ProviderTokenLimitError as e:
                    logger.warning(
                        "Provider %s/%s token limit for agent %s: %s — trying next in chain",
                        provider_name,
                        model,
                        agent_name,
                        e,
                    )
                    # Trim context before trying a new provider to reduce token usage
                    if len(context.messages) > 3:
                        context.messages = context.messages[-3:]
                    continue

                except ProviderRateLimitError as e:
                    logger.warning(
                        "Provider %s/%s rate limit for agent %s: %s — trying next in chain",
                        provider_name,
                        model,
                        agent_name,
                        e,
                    )
                    had_rate_limit = True
                    if len(context.messages) > 3:
                        context.messages = context.messages[-3:]
                    continue

                except ProviderCapabilityError as e:
                    logger.warning(
                        "Provider %s/%s capability limit for agent %s: %s — trying next in chain",
                        provider_name,
                        model,
                        agent_name,
                        e,
                    )
                    # Keep full context — the model just isn't capable enough, not a size problem
                    continue

            # End of chain: only retry if we hit rate limits (cooldowns will make us wait).
            # If all failures were capability errors there's no point trying again.
            if not had_rate_limit:
                break
            logger.info(
                "All models rate-limited for agent %s — retrying chain (pass %d/2); "
                "per-model cooldowns will gate each request",
                agent_name,
                chain_pass + 1,
            )

        return {
            "status": "all_providers_exhausted",
            "output": "All providers in the fallback chain were exhausted.",
            "artifacts": context.artifacts,
            "tool_calls_log": tool_call_log,
            "provider_used": None,
            "model_used": None,
            "iterations": 0,
        }

    async def _repair_tool_call_inputs(
        self,
        tc,
        context,
        tool_schemas: list,
    ):
        """
        When a model returns a tool call with empty inputs, use a lightweight
        dispatcher model to extract the correct parameter values from the
        conversation context and tool schema.

        Returns a new ToolUseBlock with repaired inputs, or the original tc if
        repair fails. Never raises.

        The dispatcher makes a single non-agentic call (no tool execution) —
        it only reads context and outputs a JSON object.
        """
        from providers.base import ToolUseBlock

        schema = _schema_for_tool(tc.name, tool_schemas)
        props = schema.get("properties", {})
        required = schema.get("required", [])

        # Build a compact context snippet: last 6 messages (3 turns) is enough
        # to understand what the tool should receive.
        recent_messages = context.messages[-6:] if len(context.messages) > 6 else context.messages
        context_text = "\n".join(
            f"[{m['role'].upper()}]: "
            + (m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])[:500])
            for m in recent_messages
        )

        user_msg = (
            f"Tool name: {tc.name}\n"
            f"Required parameters: {required}\n"
            f"Parameter schemas: {json.dumps(props, indent=2)}\n\n"
            f"Conversation context:\n{context_text}\n\n"
            f"Based on the conversation context, what are the correct argument values "
            f"for {tc.name}? Output ONLY a JSON object."
        )

        try:
            dispatcher_chain = _build_full_chain("tool_dispatcher")
            for provider_model in dispatcher_chain:
                provider_name, model = provider_model.split("/", 1)
                try:
                    provider = get_provider(provider_name)
                    if hasattr(provider, "get_model_wait"):
                        wait = provider.get_model_wait(model)
                        if wait > 30:
                            # Skip models with long cooldowns — repair should be fast
                            logger.debug(
                                "Dispatcher skipping %s/%s — %ds cooldown",
                                provider_name,
                                model,
                                wait,
                            )
                            continue
                        if wait > 0:
                            await asyncio.sleep(wait)

                    resp = provider.complete(
                        model=model,
                        system=_DISPATCHER_SYSTEM,
                        messages=[{"role": "user", "content": user_msg}],
                        tools=[],
                        max_tokens=512,
                        temperature=0.0,
                    )
                    raw = (resp.text or "").strip()
                    # Strip markdown fences if present
                    if raw.startswith("```"):
                        raw = re.sub(r"^```(?:json)?\s*", "", raw)
                        raw = re.sub(r"\s*```$", "", raw.rstrip())

                    repaired_input = json.loads(raw)
                    if not isinstance(repaired_input, dict):
                        raise ValueError(f"Dispatcher returned non-dict: {type(repaired_input)}")

                    logger.info(
                        "Tool dispatcher repaired %s inputs via %s/%s: %s",
                        tc.name,
                        provider_name,
                        model,
                        list(repaired_input.keys()),
                    )
                    return ToolUseBlock(id=tc.id, name=tc.name, input=repaired_input)

                except (
                    ProviderRateLimitError,
                    ProviderCapabilityError,
                    ProviderTokenLimitError,
                ) as e:
                    logger.debug("Dispatcher %s/%s unavailable: %s", provider_name, model, e)
                    continue
                except (json.JSONDecodeError, ValueError) as e:
                    logger.debug("Dispatcher %s/%s bad JSON: %s", provider_name, model, e)
                    continue
                except Exception as e:
                    logger.debug("Dispatcher %s/%s failed: %s", provider_name, model, e)
                    continue

        except Exception as exc:
            logger.debug("Tool dispatcher setup failed (non-fatal): %s", exc)

        logger.warning(
            "Tool dispatcher could not repair %s inputs — using original empty call",
            tc.name,
        )
        return tc

    async def _run_agentic_loop(
        self,
        agent_name: str,
        agent_config: dict,
        context,
        provider_name: str,
        model: str,
        system_prompt: str,
        tool_schemas: list,
        tool_call_log: list,
        session_id: str,
        cancel_token: CancellationToken | None = None,
    ) -> dict:
        provider = get_provider(provider_name)
        loop_warnings_injected = 0

        agent_max_iter = agent_config.get("max_iterations", MAX_ITERATIONS)
        agent_max_tools = agent_config.get("max_tool_calls")
        tool_call_count = 0
        for iteration in range(agent_max_iter):
            # Check cancellation before every LLM call — exits after current step
            if cancel_token is not None and cancel_token.is_cancelled:
                logger.info(
                    "Agent %s cancelled at iteration %d: %s",
                    agent_name,
                    iteration,
                    cancel_token.reason,
                )
                return {
                    "status": "cancelled",
                    "output": f"Cancelled: {cancel_token.reason}",
                    "artifacts": context.artifacts,
                    "tool_calls_log": tool_call_log,
                    "provider_used": provider_name,
                    "model_used": model,
                    "iterations": iteration,
                }

            response = await _complete_with_retry(
                provider,
                model=model,
                system=system_prompt,
                messages=_trim_messages_for_api(_repair_context(context.messages)),
                tools=tool_schemas,
                max_tokens=agent_config.get("max_tokens", 8192),
                temperature=agent_config.get("temperature", 0.2),
            )

            context.add_assistant_response(response.text, response.tool_calls)

            if response.stop_reason == "end_turn":
                self.state.set(session_id, f"context_checkpoint_{agent_name}", context.to_dict())
                return {
                    "status": "complete",
                    "output": response.text,
                    "artifacts": context.artifacts,
                    "tool_calls_log": tool_call_log,
                    "provider_used": provider_name,
                    "model_used": model,
                    "iterations": iteration + 1,
                }

            if response.stop_reason == "tool_use":
                # Hard tool-call cap: inject a stop instruction instead of executing more tools
                if agent_max_tools is not None and tool_call_count >= agent_max_tools:
                    logger.warning(
                        "Agent %s hit max_tool_calls (%d) — injecting stop instruction",
                        agent_name,
                        agent_max_tools,
                    )
                    context.messages[-1]["content"] = [
                        {
                            "type": "text",
                            "text": (
                                f"TOOL BUDGET EXHAUSTED: you have used {agent_max_tools} tool calls "
                                f"which is the maximum allowed. You MUST stop calling tools now and "
                                f"write your final response immediately based on what you have already seen."
                            ),
                        }
                    ]
                    # Remove tool_calls from the response so the loop sees end_turn next
                    context.messages[-1].pop("tool_calls", None)
                    continue

                # Repair malformed tool calls (empty inputs on tools that need params)
                # before executing them. Avoids the common loop where a model emits
                # {} for every call and then retries identically after the error.
                repaired_calls = []
                for tc in response.tool_calls:
                    if _is_malformed_tool_call(tc, tool_schemas):
                        logger.warning(
                            "Agent %s: malformed tool call %s (empty inputs) — dispatching repair",
                            agent_name,
                            tc.name,
                        )
                        tc = await self._repair_tool_call_inputs(tc, context, tool_schemas)
                    repaired_calls.append(tc)

                # Update the context message with any repaired tool calls
                if repaired_calls != response.tool_calls:
                    last_msg = context.messages[-1]
                    new_content = []
                    for block in last_msg.get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            repaired = next(
                                (r for r in repaired_calls if r.id == block["id"]), None
                            )
                            if repaired and repaired.input:
                                block = {**block, "input": repaired.input}
                        new_content.append(block)
                    context.messages[-1] = {**last_msg, "content": new_content}

                tool_results = []
                for tc in repaired_calls:
                    denied = agent_config.get("tools_denied", [])
                    needs_approval = tc.name in ALWAYS_REQUIRE_APPROVAL or agent_config.get(
                        "requires_approval", False
                    )

                    if needs_approval:
                        approved = await self.gate.request_approval(
                            agent=agent_name,
                            tool=tc.name,
                            tool_input=tc.input,
                            session_id=session_id,
                        )
                        if not approved:
                            tool_results.append(
                                {
                                    "tool_use_id": tc.id,
                                    "content": f"ABORTED: user denied {tc.name}",
                                }
                            )
                            tool_call_log.append({"tool": tc.name, "status": "denied"})
                            continue

                    result = await self._execute_tool(tc.name, tc.input, denied)
                    tool_call_log.append({"tool": tc.name, "input": tc.input, "status": "ok"})
                    tool_call_count += 1

                    if tc.name in ARTIFACT_TOOLS and isinstance(result, dict) and "path" in result:
                        context.artifacts.append(result["path"])

                    tool_results.append(
                        {
                            "tool_use_id": tc.id,
                            "content": json.dumps(result),
                        }
                    )

                context.add_tool_results(tool_results)

                loop_warning = _detect_tool_loop(context.messages)
                if loop_warning:
                    loop_warnings_injected += 1
                    if loop_warnings_injected >= LOOP_ESCALATE_AFTER:
                        raise ProviderCapabilityError(
                            f"Persistent tool loop on {provider_name}/{model} "
                            f"despite {loop_warnings_injected} warning(s)"
                        )
                    logger.warning(
                        "Loop detected for agent %s (warning %d/%d) — injecting warning",
                        agent_name,
                        loop_warnings_injected,
                        LOOP_ESCALATE_AFTER,
                    )
                    context.messages[-1]["content"].append({"type": "text", "text": loop_warning})

                self.state.set(session_id, f"context_checkpoint_{agent_name}", context.to_dict())
                await asyncio.sleep(INTER_ITERATION_DELAY)

        raise ProviderCapabilityError(
            f"Max iterations ({agent_max_iter}) reached on {provider_name}/{model} "
            f"without completion"
        )

    async def _execute_tool(self, tool_name: str, tool_input: dict, denied: list):
        if tool_name in denied:
            return {"error": f"Tool {tool_name!r} is denied for this agent"}
        handler = TOOL_REGISTRY.get(tool_name)
        if not handler:
            return {"error": f"Unknown tool: {tool_name!r}"}
        return await handler(**tool_input)

    def _inject_workspace_context(self, system_prompt: str) -> str:
        """
        Append workspace context to the system prompt:
        1. Workspace root path (sandboxing reminder)
        2. Compact repo map — tech stack, directory layout, recent commits.
           Eliminates the orientation tool calls agents waste at session start.
        3. Recent session memory for this workspace — what was done before,
           which models succeeded, what the last verdict was.
        """
        from orchestrator.memory import format_context_for_agent
        from orchestrator.repo_map import build_repo_map

        workspace = WORKSPACE_ROOT.get()

        sections: list[str] = [
            f"\n\n---\n**Workspace root:** `{workspace}`\n"
            "All file paths you read, write, or search are relative to this directory. "
            "Do not attempt to access paths outside it."
        ]

        # Repo map — compact snapshot so agents skip orientation tool calls
        try:
            repo_map = build_repo_map(workspace)
            if repo_map:
                sections.append(f"\n\n{repo_map}")
        except Exception as exc:
            logger.debug("repo_map failed (non-fatal): %s", exc)

        # Session memory — what previous runs targeting this workspace accomplished
        try:
            memory_ctx = format_context_for_agent(recent=3, workspace=str(workspace))
            if memory_ctx:
                sections.append(f"\n\n{memory_ctx}")
        except Exception as exc:
            logger.debug("memory context failed (non-fatal): %s", exc)

        return system_prompt + "".join(sections)

    def _load_system_prompt(self, path: str) -> str:
        with open(path, encoding="utf-8") as f:
            return f.read()

    def _build_tool_schemas(self, tool_names: list) -> list:
        return [TOOL_SCHEMAS[n] for n in tool_names if n in TOOL_SCHEMAS]

    async def run_cli_command(self, command: str, args: list):
        """Entry point for manual CLI triggers (review, deploy, etc.)."""
        logger.info("CLI command: %s %s", command, args)
        if command == "review":
            branch = args[args.index("--branch") + 1] if "--branch" in args else "HEAD"
            session_id = args[args.index("--session") + 1] if "--session" in args else "cli"
            task = {
                "agent": "review",
                "description": f"Review diff on branch {branch}",
                "depends_on": [],
            }
            config = self._agent_configs["review"]
            result = await self.run_agent("review", config, task, session_id)
            print(result["output"])
        elif command == "deploy":
            env = args[0] if args else "staging"
            session_id = "cli"
            task = {"agent": "devops", "description": f"Deploy to {env}", "depends_on": []}
            config = self._agent_configs["devops"]
            result = await self.run_agent("devops", config, task, session_id)
            print(result["output"])
        elif command == "workspaces":
            summary = self.workspaces.summary()
            if not summary:
                print("No active workspaces.")
            else:
                for ws in summary:
                    kind = "worktree" if ws["is_worktree"] else "direct"
                    print(f"  session={ws['session_id']}  path={ws['path']}  ({kind})")
        else:
            print(f"Unknown command: {command}")
