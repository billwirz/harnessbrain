"""
orchestrator/task_planner.py

Decomposes a raw Telegram instruction into an ordered list of agent tasks
using a lightweight LLM call (no tools, structured JSON output).

Provider chain is loaded at runtime from config/models.yaml ("task_planner"
component).  Switch profiles with MODEL_PROFILE=paid|free.
"""

import json
import logging
import re

from providers import get_provider

logger = logging.getLogger(__name__)

PLANNER_SYSTEM = """
You are a task decomposition engine for a multi-agent coding system.

Given a user instruction, output a JSON array of tasks (and ONLY the JSON array, no prose).

Each task object must have:
  "agent":       one of "feature" | "test" | "review" | "devops"
  "description": a clear, concrete instruction for that agent
  "depends_on":  list of agent names that must finish first (may be empty)

Rules:
- ALWAYS produce exactly 3 tasks: one feature, one test, one review. Never split into more.
- feature agent: ONE task covering ALL code changes. Combine everything into a single description.
- test agent: ONE task covering ALL tests. Always depends on ["feature"].
- review agent: ONE task. Always depends on ["test"].
- devops agent handles CI/CD only when explicitly requested.
- Output ONLY valid JSON. No markdown fences, no explanations.

Example output for "add foo() and bar() functions":
[
  {"agent": "feature", "description": "Add foo() and bar() functions to utils.py with docstrings", "depends_on": []},
  {"agent": "test", "description": "Write pytest tests for foo() and bar() covering happy path and edge cases", "depends_on": ["feature"]},
  {"agent": "review", "description": "Review implementation and tests for correctness and coverage", "depends_on": ["test"]}
]
"""


def _planner_chain() -> list[tuple[str, str]]:
    """Load the task_planner chain from the active models profile."""
    from config.models_loader import get_chain_tuples

    return get_chain_tuples("task_planner")


# Note: small models (qwen-2.5-7b-instruct, llama-3.1-8b) were tried as cheaper
# primary options but consistently returned invalid JSON for this JSON-only task.
# qwen3.6-plus is fast enough (~3-4s) and reliable (in the paid profile).

# How many times to retry a single model before moving on (JSON parse errors only)
_MODEL_RETRIES = 2

# Strips ```json ... ``` or ``` ... ``` fences that models sometimes add
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
# Finds the first [ ... ] array in text, even with leading prose
_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)


def _extract_json(text: str) -> str:
    """Strip markdown fences and return the raw JSON string."""
    text = text.strip()
    m = _FENCE_RE.match(text)
    if m:
        return m.group(1).strip()
    # Try to find a [ ... ] array anywhere in the text
    m = _ARRAY_RE.search(text)
    if m:
        if m.start() > 0:
            logger.debug("Task planner: stripped %d chars of leading prose", m.start())
        return m.group(0)
    return text


class TaskPlanner:
    def plan(self, user_message: str, phase: int = 1) -> list[dict]:
        tasks = None
        for provider_name, model in _planner_chain():
            for attempt in range(_MODEL_RETRIES):
                try:
                    provider = get_provider(provider_name)
                    response = provider.complete(
                        model=model,
                        system=PLANNER_SYSTEM,
                        messages=[{"role": "user", "content": user_message}],
                        tools=[],
                        max_tokens=1024,
                        temperature=0.1,
                    )
                    raw = response.text
                    if not raw.strip():
                        raise ValueError("Empty response from task planner")
                    tasks = json.loads(_extract_json(raw))
                    logger.info(
                        "Task planner succeeded with %s/%s (attempt %d)",
                        provider_name,
                        model,
                        attempt + 1,
                    )
                    break
                except Exception as e:
                    logger.warning(
                        "Task planner %s/%s attempt %d/%d failed (%s)%s",
                        provider_name,
                        model,
                        attempt + 1,
                        _MODEL_RETRIES,
                        e,
                        " — retrying" if attempt < _MODEL_RETRIES - 1 else " — trying next model",
                    )
            if tasks is not None:
                break

        if tasks is None:
            logger.error("All task planner providers failed — single feature task fallback")
            tasks = [{"agent": "feature", "description": user_message, "depends_on": []}]

        if phase < 2:
            tasks = [t for t in tasks if t.get("agent") != "devops"]

        return tasks
