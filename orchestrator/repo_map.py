"""
orchestrator/repo_map.py

Builds a compact workspace snapshot for injection into agent system prompts.

Problem it solves
-----------------
Agents currently start every session blind. Before they can do any real work
they spend 5-15 tool calls just exploring the codebase: listing directories,
reading READMEs, checking package.json, running git log. On models with tight
tool-call budgets (review agent: 8 calls max) this wastes half the budget on
orientation, not on the actual task.

Solution
--------
At session start, build a compact snapshot and inject it into the system prompt.
Agents arrive already knowing the tech stack, directory structure, and recent
history. They can use their tool budget on actual work.

Design constraints
------------------
- Must be synchronous (called from `_inject_workspace_context` which is sync)
- Must complete fast — no network calls, minimal I/O
- Must be small: ≤1500 chars default. Injected into every agent's system prompt,
  so size matters for context window budget.
- Must be safe: never raises, returns "" on any error

Two audiences: humans skimming this file, and agents with no prior context.
"""

import subprocess
from pathlib import Path

# Files whose presence reveals the tech stack
_STACK_MARKERS: dict[str, str] = {
    "package.json": "Node.js / JavaScript",
    "pyproject.toml": "Python (pyproject.toml)",
    "setup.py": "Python (setup.py)",
    "requirements.txt": "Python",
    "Cargo.toml": "Rust",
    "go.mod": "Go",
    "pom.xml": "Java / Maven",
    "build.gradle": "Java / Gradle",
    "Gemfile": "Ruby",
    "composer.json": "PHP",
    "Dockerfile": "Docker",
    "docker-compose.yml": "Docker Compose",
    "docker-compose.yaml": "Docker Compose",
}

# Directories to skip when building the tree — noise, not signal
_SKIP_DIRS: set[str] = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "workspaces",
    ".claude",
    ".ruff_cache",
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _detect_stack(workspace: Path) -> list[str]:
    """Return tech stack labels detected from manifest files."""
    found = []
    seen_labels: set[str] = set()
    for filename, label in _STACK_MARKERS.items():
        if (workspace / filename).exists() and label not in seen_labels:
            found.append(label)
            seen_labels.add(label)
    return found


def _top_level_tree(workspace: Path, max_lines: int = 18) -> str:
    """
    One-level directory tree with immediate children listed for directories.

    Skips dot-files and noise dirs. Caps at max_lines to stay compact.
    """
    lines: list[str] = []
    try:
        entries = sorted(workspace.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.name in _SKIP_DIRS:
                continue
            if len(lines) >= max_lines:
                lines.append("...")
                break
            if entry.is_dir():
                try:
                    children = sorted(
                        c.name
                        for c in entry.iterdir()
                        if not c.name.startswith(".") and c.name not in _SKIP_DIRS
                    )[:5]
                    suffix = f"  ({', '.join(children)})" if children else ""
                    lines.append(f"{entry.name}/{suffix}")
                except PermissionError:
                    lines.append(f"{entry.name}/")
            else:
                lines.append(entry.name)
    except PermissionError:
        return "(permission denied)"
    return "\n".join(lines)


def _recent_git_log(workspace: Path, n: int = 6) -> str:
    """Return the last n one-line commit messages, or "" on failure."""
    try:
        result = subprocess.run(
            ["git", "log", "--oneline", f"-{n}"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return (result.stdout or "").strip()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_repo_map(workspace: Path, max_chars: int = 1500) -> str:
    """
    Return a compact markdown snapshot of *workspace*.

    Intended for injection into agent system prompts.  Caps at max_chars to
    avoid bloating the context window.

    Returns "" if workspace does not exist or all sections are empty.
    Never raises.
    """
    if not workspace.exists():
        return ""

    try:
        parts: list[str] = []

        stack = _detect_stack(workspace)
        if stack:
            parts.append(f"**Tech stack:** {', '.join(stack)}")

        tree = _top_level_tree(workspace)
        if tree:
            parts.append(f"**Workspace layout:**\n```\n{tree}\n```")

        git_log = _recent_git_log(workspace)
        if git_log:
            parts.append(f"**Recent commits:**\n```\n{git_log}\n```")

        if not parts:
            return ""

        result = "\n\n".join(parts)
        if len(result) > max_chars:
            result = result[: max_chars - 3] + "..."
        return result

    except Exception:
        return ""
