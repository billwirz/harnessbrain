#!/usr/bin/env python3
"""
scripts/llm_lint.py

LLM-enhanced linting harness for the agent-coding-pyramid codebase.

Two layers of checking:

  Layer 1 — Static (always runs, always blocks commits on failure)
    • ruff        — style, imports, bugs, security (via bandit rules)
    • mypy        — type checking on staged/target files
    • AST checker — project-specific rules from CLAUDE.md that no standard
                    linter catches:
                      ENCODING_SUBPROCESS  subprocess text=True missing encoding
                      ENCODING_OPEN        open() missing encoding
                      ENTRYPOINT_STDOUT    __main__ missing stdout reconfigure

  Layer 2 — LLM analysis (advisory by default, blocking with --strict)
    • Sends the git diff + static findings to a free LLM via the capability
      ladder defined in config/models.yaml (linter component).
    • Catches logic bugs, codebase-inconsistent patterns, subtle security
      issues that static analysis cannot detect.
    • Falls back through the full free chain; works offline via local/mistral-nemo.

Usage
-----
    python scripts/llm_lint.py                # staged files (pre-commit mode)
    python scripts/llm_lint.py --all          # entire codebase
    python scripts/llm_lint.py path/to/a.py  # specific files
    python scripts/llm_lint.py --no-llm       # static only (fast)
    python scripts/llm_lint.py --strict       # LLM critical findings also block

Environment
-----------
    OPENROUTER_API_KEY   Required for LLM analysis; skip LLM step if absent.
    MODEL_PROFILE        "free" (default) or "paid"
    LOCAL_MODEL_ENABLED  "1" (default) | "0"
    OLLAMA_HOST          Ollama endpoint (default: http://localhost:11434)
    LLM_LINT_SKIP        "1" → skip LLM step entirely
    LLM_LINT_STRICT      "1" → LLM critical/high findings also block commit
    LLM_LINT_TIMEOUT     Seconds to wait per LLM attempt (default: 60)

Exit codes
----------
    0  All checks pass (or only advisory LLM findings without --strict)
    1  Static violations found, or (with --strict) LLM critical/high issues
    2  Internal error (bad config, import failure, etc.)
"""

from __future__ import annotations

import argparse
import ast
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# ── stdout reconfigure — CLAUDE.md requirement for entry-point scripts ────────
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ── Project root (this file lives in scripts/) ───────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s", stream=sys.stderr)
logger = logging.getLogger(__name__)

# ── ANSI colour helpers (disabled on non-TTY) ─────────────────────────────────
_TTY = sys.stdout.isatty()


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _TTY else text


def red(t: str) -> str:
    return _c("31", t)


def yellow(t: str) -> str:
    return _c("33", t)


def green(t: str) -> str:
    return _c("32", t)


def bold(t: str) -> str:
    return _c("1", t)


def dim(t: str) -> str:
    return _c("2", t)


# ─────────────────────────────────────────────────────────────────────────────
# Data model
# ─────────────────────────────────────────────────────────────────────────────

# Severity ordering for sorting output
_SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _sev_colour(sev: str) -> str:
    fn = {
        "critical": red,
        "high": red,
        "medium": yellow,
        "low": dim,
    }.get(sev, dim)
    return fn(sev.upper())


# ─────────────────────────────────────────────────────────────────────────────
# 1. File collection
# ─────────────────────────────────────────────────────────────────────────────


def get_staged_files() -> list[Path]:
    """Return absolute paths of staged Python files that exist on disk."""
    r = subprocess.run(
        ["git", "diff", "--staged", "--name-only", "--diff-filter=ACMR"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(PROJECT_ROOT),
    )
    if r.returncode != 0:
        return []
    return [
        PROJECT_ROOT / f
        for f in r.stdout.splitlines()
        if f.endswith(".py") and (PROJECT_ROOT / f).exists()
    ]


def get_staged_diff() -> str:
    """Return the full unified diff of staged changes."""
    r = subprocess.run(
        ["git", "diff", "--staged"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(PROJECT_ROOT),
    )
    return r.stdout or ""


def get_all_python_files() -> list[Path]:
    """Return all Python source files in the project (excluding generated dirs)."""
    excludes = {"workspaces", "runtime", ".git", ".venv", "cdk.out", "__pycache__"}
    return [p for p in PROJECT_ROOT.rglob("*.py") if not any(part in excludes for part in p.parts)]


def get_doc_snippets(snippet_chars: int = 150) -> str:
    """
    Return a compact listing of every .md file in the project with a short
    opening snippet so the LLM knows what each document covers.

    Excludes generated / vendored paths.  Output is plain text, one entry per
    line, ready to drop into a prompt section.
    """
    excludes = {".git", ".venv", "cdk.out", "__pycache__", ".pytest_cache", "node_modules"}
    lines: list[str] = []
    for md in sorted(PROJECT_ROOT.rglob("*.md")):
        if any(part in excludes for part in md.parts):
            continue
        rel = md.relative_to(PROJECT_ROOT)
        try:
            text = md.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        # Use first non-empty line as the title context, then fill to snippet_chars
        snippet = " ".join(text.split())[:snippet_chars].replace("\n", " ")
        lines.append(f"  {rel}: {snippet}")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Static linters — ruff and mypy
# ─────────────────────────────────────────────────────────────────────────────


def run_ruff(files: list[Path]) -> tuple[list[dict], str]:
    """
    Run ruff on *files*.

    Returns (findings, raw_text).
    Each finding: {file, line, col, code, message, fix_available}
    """
    if not files:
        return [], ""

    cmd = [
        sys.executable,
        "-m",
        "ruff",
        "check",
        "--output-format=json",
        "--no-cache",
        "--",
    ] + [str(f) for f in files]

    r = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(PROJECT_ROOT),
    )

    findings: list[dict] = []
    raw = (r.stdout or "") + (r.stderr or "")

    try:
        data = json.loads(r.stdout or "[]")
        for item in data:
            loc = item.get("location") or {}
            findings.append(
                {
                    "file": item.get("filename", ""),
                    "line": loc.get("row", 0),
                    "col": loc.get("column", 0),
                    "code": item.get("code", ""),
                    "message": item.get("message", ""),
                    "fix_available": bool(item.get("fix")),
                }
            )
    except (json.JSONDecodeError, AttributeError):
        # ruff not installed or produced non-JSON output
        logger.debug("ruff JSON parse failed; raw: %s", raw[:200])

    return findings, raw


_MYPY_LINE_RE = re.compile(r"^(.+?):(\d+):(\d+):\s+(\w+):\s+(.+)$")


def run_mypy(files: list[Path]) -> tuple[list[dict], str]:
    """
    Run mypy on *files*.

    Returns (findings, raw_text).
    Each finding: {file, line, severity, message}
    """
    if not files:
        return [], ""

    cmd = [
        sys.executable,
        "-m",
        "mypy",
        "--ignore-missing-imports",
        "--no-error-summary",
        "--show-column-numbers",
        "--show-error-codes",
        "--",
    ] + [str(f) for f in files]

    r = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(PROJECT_ROOT),
    )

    findings: list[dict] = []
    raw = (r.stdout or "") + (r.stderr or "")

    for line in raw.splitlines():
        m = _MYPY_LINE_RE.match(line)
        if m:
            fpath, row, _col, sev, msg = m.groups()
            if sev in ("error", "warning"):
                findings.append(
                    {
                        "file": fpath,
                        "line": int(row),
                        "severity": sev,
                        "message": msg,
                    }
                )

    return findings, raw


# ─────────────────────────────────────────────────────────────────────────────
# 3. Custom AST checker — CLAUDE.md project rules
# ─────────────────────────────────────────────────────────────────────────────


class _ClaudeMdChecker(ast.NodeVisitor):
    """
    Enforce project-specific rules from CLAUDE.md that ruff cannot catch:

      ENCODING_SUBPROCESS  subprocess.run/Popen/check_output with text=True
                           must also have encoding="utf-8".
      ENCODING_OPEN        builtin open() calls must have encoding="utf-8"
                           (binary modes "rb", "wb", "ab" are exempt).
      ENTRYPOINT_STDOUT    Scripts with if __name__ == "__main__" must
                           reconfigure sys.stdout/stderr for UTF-8.
    """

    def __init__(self, filepath: Path) -> None:
        self.filepath = filepath
        self.findings: list[dict] = []
        self._has_main_guard = False
        self._has_stdout_reconfig = False

    def _add(self, node: ast.AST, rule: str, message: str, fix: str) -> None:
        self.findings.append(
            {
                "severity": "critical",
                "file": str(self.filepath.relative_to(PROJECT_ROOT)),
                "line": getattr(node, "lineno", 0),
                "rule": rule,
                "message": message,
                "fix": fix,
            }
        )

    @staticmethod
    def _kwarg_names(node: ast.Call) -> set[str]:
        return {kw.arg for kw in node.keywords if kw.arg}

    @staticmethod
    def _kwarg_value(node: ast.Call, name: str) -> ast.expr | None:
        for kw in node.keywords:
            if kw.arg == name:
                return kw.value
        return None

    @staticmethod
    def _is_true(node: ast.expr | None) -> bool:
        return isinstance(node, ast.Constant) and node.value is True

    @staticmethod
    def _const_str(node: ast.expr | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    # ------------------------------------------------------------------
    # subprocess calls
    # ------------------------------------------------------------------

    _SUBPROCESS_FNS = frozenset({"run", "Popen", "check_output", "check_call", "call"})

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        self.generic_visit(node)

        func = node.func

        # subprocess.<fn>(...)
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
            and func.attr in self._SUBPROCESS_FNS
        ):
            self._check_subprocess(node, func.attr)

        # open(...)
        elif (
            isinstance(func, ast.Name)
            and func.id == "open"
            or (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in ("io", "codecs")
                and func.attr == "open"
            )
        ):
            self._check_open(node)

    def _check_subprocess(self, node: ast.Call, fn_name: str) -> None:
        kwargs = self._kwarg_names(node)
        text_val = self._kwarg_value(node, "text")
        if self._is_true(text_val) and "encoding" not in kwargs:
            self._add(
                node,
                "ENCODING_SUBPROCESS",
                f"subprocess.{fn_name}() with text=True is missing encoding='utf-8'",
                "Add encoding='utf-8', errors='replace' to the call",
            )

    def _check_open(self, node: ast.Call) -> None:
        kwargs = self._kwarg_names(node)
        if "encoding" in kwargs:
            return  # already explicit — OK

        # Determine mode: positional arg[1] or keyword "mode"
        mode_node = self._kwarg_value(node, "mode")
        if mode_node is None and len(node.args) >= 2:
            mode_node = node.args[1]

        mode = self._const_str(mode_node) or ""
        # Binary modes don't accept encoding
        if "b" in mode:
            return

        self._add(
            node,
            "ENCODING_OPEN",
            "open() call missing encoding='utf-8'",
            "Add encoding='utf-8' (and errors='replace' if reading external content)",
        )

    # ------------------------------------------------------------------
    # Entry-point stdout reconfiguration
    # ------------------------------------------------------------------

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        """Detect `if __name__ == "__main__":` guard."""
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "__name__"
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq)
            and len(test.comparators) == 1
            and self._const_str(test.comparators[0]) == "__main__"
        ):
            self._has_main_guard = True
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:  # noqa: N802
        """Detect sys.stdout.reconfigure(...) calls anywhere in the module."""
        if (
            node.attr == "reconfigure"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr in ("stdout", "stderr")
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "sys"
        ):
            self._has_stdout_reconfig = True
        self.generic_visit(node)

    def finalize(self) -> None:
        """Called after full tree walk to emit file-level findings."""
        if self._has_main_guard and not self._has_stdout_reconfig:
            # Synthesise a finding at line 1 (file-level)
            self.findings.append(
                {
                    "severity": "critical",
                    "file": str(self.filepath.relative_to(PROJECT_ROOT)),
                    "line": 1,
                    "rule": "ENTRYPOINT_STDOUT",
                    "message": (
                        "Entry-point script has if __name__=='__main__' but "
                        "does not reconfigure sys.stdout/stderr for UTF-8"
                    ),
                    "fix": (
                        "Add before any output:\n"
                        "  if hasattr(sys.stdout, 'reconfigure'):\n"
                        "      sys.stdout.reconfigure(encoding='utf-8', errors='replace')\n"
                        "  if hasattr(sys.stderr, 'reconfigure'):\n"
                        "      sys.stderr.reconfigure(encoding='utf-8', errors='replace')"
                    ),
                }
            )


def run_ast_checks(files: list[Path]) -> list[dict]:
    """
    Run the CLAUDE.md AST checker on *files*.
    Returns list of finding dicts (severity always "critical").
    """
    all_findings: list[dict] = []
    for fpath in files:
        try:
            source = fpath.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(fpath))
        except SyntaxError:
            continue  # ruff will already report the syntax error

        checker = _ClaudeMdChecker(fpath)
        checker.visit(tree)
        checker.finalize()
        all_findings.extend(checker.findings)

    return all_findings


# ─────────────────────────────────────────────────────────────────────────────
# 4. Model chain loading
# ─────────────────────────────────────────────────────────────────────────────


def _load_model_chain() -> list[tuple[str, str]]:
    """
    Load the linter escalation chain from config/models.yaml.

    Returns list of (provider, model) tuples, e.g.
      [("openrouter", "meta-llama/llama-3.3-70b-instruct:free"), ...]

    Falls back to the active profile's capability_ladder when the "linter"
    component override is not defined.  Local model entries are stripped when
    LOCAL_MODEL_ENABLED != "1".
    """
    try:
        import yaml  # pyyaml is in requirements.txt
    except ImportError:
        return [("openrouter", "meta-llama/llama-3.3-70b-instruct:free")]

    config_path = PROJECT_ROOT / "config" / "models.yaml"
    try:
        with config_path.open(encoding="utf-8") as fh:
            raw: dict = yaml.safe_load(fh) or {}
    except OSError:
        return [("openrouter", "meta-llama/llama-3.3-70b-instruct:free")]

    profile_name = os.environ.get("MODEL_PROFILE", raw.get("active_profile", "free"))
    try:
        profile = raw["profiles"][profile_name]
    except KeyError:
        return [("openrouter", "meta-llama/llama-3.3-70b-instruct:free")]

    overrides = profile.get("overrides") or {}
    chain: list[str] = list(overrides.get("linter") or profile.get("capability_ladder") or [])

    if os.environ.get("LOCAL_MODEL_ENABLED", "1") != "1":
        chain = [e for e in chain if not e.startswith("local/")]

    result: list[tuple[str, str]] = []
    for entry in chain:
        provider, _, model = entry.partition("/")
        if provider and model:
            result.append((provider, model))

    return result or [("openrouter", "meta-llama/llama-3.3-70b-instruct:free")]


# ─────────────────────────────────────────────────────────────────────────────
# 5. LLM analysis
# ─────────────────────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """
You are a strict code reviewer for a Python AI-orchestration codebase.
Your role: find bugs and rule violations that static linters miss.

## Project Rules (CLAUDE.md) — violations are CRITICAL severity

### ENCODING_SUBPROCESS
subprocess.run() / Popen() with text=True MUST also have:
  encoding="utf-8"  AND  errors="replace"
BAD:  subprocess.run(cmd, capture_output=True, text=True)
GOOD: subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")

### ENCODING_OPEN
Every open() call MUST specify encoding="utf-8".
BAD:  open(path)           open(path, "w")
GOOD: open(path, encoding="utf-8")   open(path, "w", encoding="utf-8")
Exception: binary modes (rb, wb, ab) are exempt.

### PATH_CONCATENATION
Never use string + "/" + string for filesystem paths. Use pathlib or os.path.join.
BAD:  base + "/subdir/file.json"     "dir/" + name
GOOD: Path(base) / "subdir" / "file.json"

### ENTRYPOINT_STDOUT
Entry-point scripts (files with if __name__ == "__main__") must reconfigure
sys.stdout and sys.stderr before any output:
  if hasattr(sys.stdout, "reconfigure"):
      sys.stdout.reconfigure(encoding="utf-8", errors="replace")
  if hasattr(sys.stderr, "reconfigure"):
      sys.stderr.reconfigure(encoding="utf-8", errors="replace")

## What to check in the diff

1. Violations of the four project rules above → severity: critical
2. Python bugs static analysis misses: None-dereference, off-by-one, unreachable code,
   mutation of a default mutable argument, accidental variable shadowing → severity: high
3. Security: hardcoded secrets, command injection, path traversal → severity: high
4. Logic inconsistencies vs surrounding code (different error-handling strategy,
   missing guard that exists in every similar function) → severity: medium
5. Minor style issues inconsistent with the codebase → severity: low
6. DOC_DRIFT: If the diff changes behaviour, config, APIs, or CLI flags that are
   described in the documentation files listed in "Documentation files" below,
   flag the specific doc file(s) that are now stale → severity: medium.
   Use file = the doc path, line = 1, rule = "DOC_DRIFT".
   Only flag this when the diff clearly changes something the doc describes —
   do not flag speculatively.

DO NOT report issues already flagged in the static linter output below.
DO NOT report issues outside the changed lines unless they are directly caused
by the change.

## Output format

Respond ONLY with valid JSON (no markdown fences, no prose):
{
  "findings": [
    {
      "severity": "critical|high|medium|low",
      "file": "relative/path/to/file.py",
      "line": 42,
      "rule": "RULE_ID_OR_SHORT_SLUG",
      "message": "one-sentence description of the issue",
      "fix": "concrete fix (one line or brief snippet)"
    }
  ],
  "summary": "N issues: X critical, Y high, Z medium, W low"
}

If no issues found: {"findings": [], "summary": "Clean"}
""".strip()


def _strip_fences(text: str) -> str:
    """Remove markdown code fences if the model wraps JSON in them."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        # drop first line (```json or ```) and last line (```)
        end = len(lines) - 1 if lines[-1].strip() == "```" else len(lines)
        text = "\n".join(lines[1:end])
    return text.strip()


def _call_openrouter(model: str, user_msg: str, timeout: int) -> dict[str, Any] | None:
    """Call an OpenRouter model. Returns parsed JSON dict or None on failure."""
    try:
        import openai  # type: ignore[import]
    except ImportError:
        return None

    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        return None

    client = openai.OpenAI(
        api_key=api_key,
        base_url="https://openrouter.ai/api/v1",
        timeout=float(timeout),
    )
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            max_tokens=2048,
            temperature=0.0,
        )
        raw = (resp.choices[0].message.content or "").strip()
        return json.loads(_strip_fences(raw))
    except openai.RateLimitError:
        logger.debug("Rate-limited on %s — trying next model", model)
        return None
    except openai.NotFoundError:
        logger.debug("Model not found: %s", model)
        return None
    except json.JSONDecodeError as exc:
        logger.debug("JSON parse failed from %s: %s", model, exc)
        return None
    except Exception as exc:  # noqa: BLE001
        logger.debug("OpenRouter call failed (%s): %s", model, exc)
        return None


def _call_ollama(model: str, user_msg: str, timeout: int) -> dict[str, Any] | None:
    """Call a local Ollama model. Returns parsed JSON dict or None on failure."""
    try:
        import openai  # type: ignore[import]
    except ImportError:
        return None

    host = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
    client = openai.OpenAI(
        api_key="ollama",
        base_url=f"{host}/v1",
        timeout=float(timeout),
    )
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            max_tokens=2048,
            temperature=0.0,
        )
        raw = (resp.choices[0].message.content or "").strip()
        return json.loads(_strip_fences(raw))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Ollama call failed (%s): %s", model, exc)
        return None


def run_llm_analysis(
    diff: str,
    ruff_raw: str,
    mypy_raw: str,
    ast_findings: list[dict],
    files: list[Path],
) -> list[dict]:
    """
    Run LLM analysis using the free model capability ladder.

    Returns list of finding dicts. Returns [] on skip or any failure.
    This function never raises.
    """
    if os.environ.get("LLM_LINT_SKIP", "0") == "1":
        return []

    api_key = os.environ.get("OPENROUTER_API_KEY")
    local_enabled = os.environ.get("LOCAL_MODEL_ENABLED", "1") == "1"
    if not api_key and not local_enabled:
        logger.debug("No API key and local model disabled — skipping LLM analysis")
        return []

    timeout = int(os.environ.get("LLM_LINT_TIMEOUT", "60"))

    # Build user message
    file_list = "\n".join(str(f.relative_to(PROJECT_ROOT)) for f in files)

    static_parts: list[str] = []
    if ruff_raw.strip():
        static_parts.append(f"### Ruff\n```\n{ruff_raw.strip()[:2000]}\n```")
    if mypy_raw.strip():
        static_parts.append(f"### Mypy\n```\n{mypy_raw.strip()[:2000]}\n```")
    if ast_findings:
        ast_txt = "\n".join(
            f"  {f['file']}:{f['line']} [{f['rule']}] {f['message']}" for f in ast_findings
        )
        static_parts.append(
            f"### AST checks (already reported — do not repeat)\n```\n{ast_txt}\n```"
        )
    static_section = "\n\n".join(static_parts) if static_parts else "No static issues found."

    diff_trimmed = diff[:6000] if diff else "(no diff — full-file scan)"
    doc_snippets = get_doc_snippets()

    user_msg = f"""## Files in scope
{file_list}

## Documentation files (check for DOC_DRIFT)
{doc_snippets}

## Static linter output (already reported — do NOT repeat these)
{static_section}

## Git diff (focus here)
```diff
{diff_trimmed}
```
""".strip()

    chain = _load_model_chain()

    for provider, model in chain:
        logger.debug("Trying LLM lint with %s/%s", provider, model)
        if provider == "local":
            result = _call_ollama(model, user_msg, timeout)
        elif provider == "openrouter":
            if not api_key:
                continue
            result = _call_openrouter(model, user_msg, timeout)
        else:
            continue

        if result is not None:
            findings = result.get("findings") or []
            logger.debug("LLM lint: %d findings from %s/%s", len(findings), provider, model)
            return findings  # type: ignore[return-value]

    logger.debug("All LLM lint attempts exhausted — no AI findings")
    return []


# ─────────────────────────────────────────────────────────────────────────────
# 6. Output formatting
# ─────────────────────────────────────────────────────────────────────────────


def _fmt_loc(finding: dict) -> str:
    f = finding.get("file", "")
    ln = finding.get("line", 0)
    return f"{f}:{ln}" if ln else f


def print_static_findings(label: str, findings: list[dict]) -> None:
    if not findings:
        return
    print(bold(f"\n── {label} ({'auto-fixable' if label == 'Ruff' else 'review required'}) ──"))
    for f in sorted(findings, key=lambda x: (x.get("file", ""), x.get("line", 0))):
        loc = dim(_fmt_loc(f))
        code = yellow(f.get("code") or f.get("severity") or "")
        msg = f.get("message", "")
        fix_hint = dim("  [auto-fix available]") if f.get("fix_available") else ""
        print(f"  {loc}  {code}  {msg}{fix_hint}")


def print_ast_findings(findings: list[dict]) -> None:
    if not findings:
        return
    print(bold("\n── CLAUDE.md rules (AST checker) ──"))
    for f in sorted(findings, key=lambda x: (x.get("file", ""), x.get("line", 0))):
        loc = dim(_fmt_loc(f))
        rule = red(f.get("rule", ""))
        msg = f.get("message", "")
        fix = f.get("fix", "")
        print(f"  {loc}  {rule}  {msg}")
        if fix:
            for line in fix.splitlines():
                print(f"         {dim(line)}")


def print_llm_findings(findings: list[dict]) -> None:
    if not findings:
        return
    sorted_f = sorted(
        findings,
        key=lambda x: (
            _SEV_ORDER.get(x.get("severity", "low"), 9),
            x.get("file", ""),
            x.get("line", 0),
        ),
    )
    print(bold("\n── LLM analysis ──"))
    for f in sorted_f:
        sev = f.get("severity", "low")
        loc = dim(_fmt_loc(f))
        rule = bold(f.get("rule") or sev.upper())
        msg = f.get("message", "")
        fix = f.get("fix", "")
        print(f"  {_sev_colour(sev)}  {loc}  {rule}: {msg}")
        if fix:
            print(f"         {dim('fix:')} {fix}")


# ─────────────────────────────────────────────────────────────────────────────
# 7. Main
# ─────────────────────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(
        description="LLM-enhanced linting harness (static + AI analysis)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--all",
        action="store_true",
        help="Lint entire codebase (not just staged files)",
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="Specific files to lint (overrides --staged / --all)",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Skip LLM analysis; run static checkers only",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail commit on LLM critical/high findings (default: advisory only)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_out",
        help="Emit all findings as JSON on stdout (for tooling integration)",
    )
    args = parser.parse_args()

    if args.no_llm:
        os.environ["LLM_LINT_SKIP"] = "1"
    if args.strict:
        os.environ["LLM_LINT_STRICT"] = "1"

    # ── Determine target files ────────────────────────────────────────────────
    if args.files:
        py_files = [f.resolve() for f in args.files if f.suffix == ".py" and f.exists()]
        # When called from pre-commit (pass_filenames: true), the files ARE the
        # staged files. Get the staged diff for LLM context; empty string if
        # not in a git commit context.
        diff = get_staged_diff()
    elif args.all:
        py_files = get_all_python_files()
        diff = ""
    else:
        # Default: staged files (pre-commit mode)
        py_files = get_staged_files()
        diff = get_staged_diff()

    if not py_files:
        if not args.json_out:
            print(green("✓ No Python files to lint"))
        return 0

    if not args.json_out:
        print(f"Linting {len(py_files)} file(s)…")

    # ── Layer 1: static analysis ──────────────────────────────────────────────
    # When invoked by pre-commit (PRE_COMMIT=1), ruff-format and ruff-check
    # have already run as earlier hooks — skip the redundant re-run.
    if os.environ.get("PRE_COMMIT"):
        ruff_findings, ruff_raw = [], ""
    else:
        ruff_findings, ruff_raw = run_ruff(py_files)
    mypy_findings, mypy_raw = run_mypy(py_files)
    ast_findings = run_ast_checks(py_files)

    # ── Layer 2: LLM analysis ─────────────────────────────────────────────────
    llm_findings: list[dict] = []
    if not args.no_llm and os.environ.get("LLM_LINT_SKIP", "0") != "1":
        if not args.json_out:
            api_key = os.environ.get("OPENROUTER_API_KEY")
            local_ok = os.environ.get("LOCAL_MODEL_ENABLED", "1") == "1"
            if api_key or local_ok:
                print(dim("  Running LLM analysis via free model chain…"))
            else:
                print(dim("  LLM analysis skipped (no OPENROUTER_API_KEY, LOCAL_MODEL_ENABLED=0)"))
        llm_findings = run_llm_analysis(diff, ruff_raw, mypy_raw, ast_findings, py_files)

    # ── Output ────────────────────────────────────────────────────────────────
    if args.json_out:
        all_findings = (
            [{"layer": "ruff", **f} for f in ruff_findings]
            + [{"layer": "mypy", **f} for f in mypy_findings]
            + [{"layer": "ast", **f} for f in ast_findings]
            + [{"layer": "llm", **f} for f in llm_findings]
        )
        print(json.dumps({"findings": all_findings}, indent=2, ensure_ascii=False))
    else:
        print_static_findings("Ruff", ruff_findings)
        print_static_findings("Mypy", mypy_findings)
        print_ast_findings(ast_findings)
        print_llm_findings(llm_findings)

    # ── Exit code ─────────────────────────────────────────────────────────────
    static_fail = bool(ruff_findings or mypy_findings or ast_findings)

    llm_critical = [f for f in llm_findings if f.get("severity") in ("critical", "high")]
    llm_fail = bool(llm_critical) and os.environ.get("LLM_LINT_STRICT", "0") == "1"

    if not args.json_out:
        if static_fail:
            counts = []
            if ruff_findings:
                fixes = sum(1 for f in ruff_findings if f.get("fix_available"))
                hint = f" ({fixes} auto-fixable: run `ruff check --fix`)" if fixes else ""
                counts.append(f"{len(ruff_findings)} ruff{hint}")
            if mypy_findings:
                counts.append(f"{len(mypy_findings)} mypy")
            if ast_findings:
                counts.append(f"{len(ast_findings)} CLAUDE.md")
            print(red(f"\n✗ Static linting failed: {', '.join(counts)}"))
        elif llm_fail:
            print(red(f"\n✗ LLM found {len(llm_critical)} critical/high issues (--strict mode)"))
        elif llm_findings and not llm_fail:
            by_sev: dict[str, int] = {}
            for f in llm_findings:
                s = f.get("severity", "low")
                by_sev[s] = by_sev.get(s, 0) + 1
            summary = ", ".join(
                f"{v} {k}"
                for k, v in sorted(by_sev.items(), key=lambda kv: _SEV_ORDER.get(kv[0], 9))
            )
            print(
                yellow(
                    f"\n⚠  LLM advisory: {summary}  (set LLM_LINT_STRICT=1 or --strict to block)"
                )
            )
        else:
            print(green("\n✓ All checks passed"))

    return 1 if (static_fail or llm_fail) else 0


if __name__ == "__main__":
    sys.exit(main())
