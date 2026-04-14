# User Guide — Agent Coding Pyramid

This guide goes beyond the quickstart. It covers every mode the harness can run in, how to get the most out of it, how workspace isolation works, how to tune the model chain, and how to experiment without breaking anything.

If you haven't set up the harness yet, start with [setup.md](setup.md).

---

## Table of contents

1. [Running modes](#running-modes)
2. [Sending tasks from Telegram](#sending-tasks-from-telegram)
3. [Workspace isolation — working on any repo](#workspace-isolation--working-on-any-repo)
4. [The approval gate](#the-approval-gate)
5. [The pipeline in depth](#the-pipeline-in-depth)
6. [Tweaking models and the capability chain](#tweaking-models-and-the-capability-chain)
7. [Trying free models](#trying-free-models)
8. [Credit monitoring](#credit-monitoring)
9. [The arena driver — batch testing without Telegram](#the-arena-driver--batch-testing-without-telegram)
10. [Audit log viewer](#audit-log-viewer)
11. [Console mode — local development and CI](#console-mode--local-development-and-ci)
12. [Manual CLI commands](#manual-cli-commands)
13. [Advanced tuning](#advanced-tuning)
14. [Troubleshooting](#troubleshooting)

---

## Running modes

The harness has three distinct running modes:

### 1. Production mode (Telegram)

```bash
python3 orchestrator/main.py serve
```

Full Telegram integration. You send tasks from your phone, agents run, screenshots and results come back. This is the mode you use day-to-day.

Requires: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `OPENROUTER_API_KEY`.

### 2. Console / mock mode (no Telegram)

```bash
# Option A: flag
python3 orchestrator/main.py serve --mock

# Option B: environment variable
BRIDGE_MODE=console python3 orchestrator/main.py serve
```

Replaces Telegram with stdin/stdout. You type tasks at the `>>` prompt, agent output appears on screen, approval requests print to stdout and you type `APPROVE <token>` or `DENY <token>` to respond. No Telegram credentials needed — useful for local testing or CI.

### 3. Arena driver (headless batch runs)

```bash
python scripts/arena_drive.py "Add a utils/greet.py module with greet(name) -> str"
```

Drives the full pipeline programmatically against an external repository. No human in the loop — writes are auto-approved, commits are auto-denied. Used for testing the harness itself. See [The arena driver](#the-arena-driver--batch-testing-without-telegram).

---

## Sending tasks from Telegram

Send any natural-language message to your bot. The task planner decomposes it and the pipeline runs.

### Simple task

```
Add a Python function validate_email(email: str) -> bool that checks an email is valid using a regex.
```

The planner generates: feature (write code) → test (write tests) → review (review and screenshot).

### Targeting a specific repository

Prefix with a path or URL:

```
/path/to/my/project — add a login endpoint to src/api/auth.py
https://github.com/me/my-repo — fix the failing test in tests/test_parser.py
```

Agents work in an isolated git worktree of that project. The harness is untouched. See [Workspace isolation](#workspace-isolation--working-on-any-repo) for details.

### Built-in commands

```
/review              — run the review agent on the current branch diff
/screenshot <url>    — take a screenshot of a URL and send it to Telegram
/deploy staging      — trigger the devops agent for staging (Phase 2+, requires approval)
```

### Continuing a session

If the bot restarts mid-task, it will detect the interrupted session and prompt:

```
[RESTART] Interrupted session found.
Remaining agents: test, review
Send 'Continue' to resume.
```

Reply `Continue` to resume from where it left off.

---

## Workspace isolation — working on any repo

The harness can work on any git repository without touching itself. This is the most powerful feature for real-world use.

### How it works

When a task targets an external path or URL, `WorkspaceManager` creates a git worktree of the target repository under `workspaces/<session_id>/` on branch `agent/<session_id>`. All file tools (`read_file`, `write_file`, `search_files`) are scoped to this directory — agents cannot read or modify files outside it.

When the session ends (or crashes), `teardown()` removes the worktree and deletes the branch.

### Via Telegram

Include the path or URL in your message:

```
C:\Users\me\Code\my-project — add a rate limiter to the API
~/Code/my-project — same thing, home-relative path
https://github.com/me/my-repo — clone and work on it
git@github.com:me/my-repo.git — SSH clone
```

The system extracts the target, sets up the workspace, and agents operate inside it.

### Via arena driver

```bash
# Env var (preferred — doesn't need to match message format)
ARENA_PATH=C:/Users/me/Code/my-project python scripts/arena_drive.py "Add feature X"

# Or edit the ARENA_PATH default in arena_drive.py
```

### What isolation guarantees

- **Branch-scoped writes:** all code written goes to `agent/<session_id>` branch, not `main`
- **No harness bleed:** the harness Python files are never in scope for agents
- **Crash-safe:** if the session errors mid-way, teardown still removes the worktree
- **Concurrent sessions:** each session gets its own worktree — you can run multiple tasks in parallel without conflict

### Reviewing the output

After the session ends, the branch `agent/<session_id>` exists in the target repo. Review it normally:

```bash
cd C:/path/to/target-repo
git log agent/arena-1234567890 --oneline
git diff main...agent/arena-1234567890
```

Then merge or discard as you see fit.

---

## The approval gate

Every destructive action pauses and sends you:

```
APPROVAL NEEDED
Agent:   feature
Action:  write_file
Detail:  {"path": "src/auth/login.py", "content": "..."}

Reply:   APPROVE A1B2C3D4
      or DENY    A1B2C3D4
```

- Reply `APPROVE A1B2C3D4` (your token will differ) to allow it
- Reply `DENY A1B2C3D4` to block it — the agent receives a rejection and may try an alternative
- If you don't reply within 30 minutes, it times out and the agent aborts

**Actions that always require approval:**
- `write_file` — any file write
- `delete_file` — any deletion
- `git_commit` — any commit
- `git_push` — any push
- `aws_deploy` — any AWS operation

**Actions always allowed without approval:**
- `read_file`, `search_files`, `git_status`, `git_diff`, `git_log`
- `run_shell` — allowlisted read-only commands only (Phase 1)
- `take_screenshot`

---

## The pipeline in depth

Each task goes through three stages:

### 1. Task planner

`qwen/qwen3.6-plus` (fallback: `anthropic/claude-sonnet-4-6`) decomposes your message into an ordered list of `{agent, description}` sub-tasks. Takes ~3–4 seconds.

### 2. Feature agent

Implements what you asked. Budget: up to 20 LLM iterations, 40 tool calls. Calls `read_file`, `search_files`, `git_diff`, then `write_file` (gated by approval).

### 3. Test agent

Writes pytest tests for the feature. Budget: up to 20 iterations, 30 tool calls. Never touches source files.

### 4. Review agent

Reads the diff, reads relevant source files, may run tests via `run_shell`, may take a screenshot. Returns:

```
VERDICT: PASS
VERDICT: NEEDS_CHANGES
VERDICT: FAIL
```

### What happens on NEEDS_CHANGES

The harness re-runs the **feature and test agents** at the **same capability level**, injecting the blocking issues from the review as a fix prompt. Retries up to 2 times before moving on.

### What happens on FAIL

The harness escalates to the **next capability level** (e.g. qwen → glm → claude-sonnet) and re-runs the full feature → test → review cycle. If the top of the chain also fails, the session is marked failed and you're notified.

### Notification format

Each agent sends a plain-text status to Telegram on completion:

```
feature done [qwen3.6-plus]: added rate limiter middleware with per-IP tracking
test done [qwen3.6-plus]: wrote 3 tests covering normal, edge, and overload cases
review PASS [qwen3.6-plus]: implementation clean, all tests pass
```

---

## Tweaking models and the capability chain

All configuration is in `config/agents.yaml`. Changes take effect on the next session — no restart needed during `serve` mode.

### Change the primary model for an agent

```yaml
feature:
  model: qwen/qwen3.6-plus          # ← change this
  model_provider: openrouter
```

Browse available models at `openrouter.ai/models`. Use the model's full slug from that page.

### Change the fallback chain

```yaml
feature:
  fallback_chain:
    - openrouter/z-ai/glm-5.1
    - openrouter/anthropic/claude-sonnet-4-6
```

The chain fires in order on:
- Token or rate limit hit
- Max iterations exhausted without completion
- Tool-call loop detected
- Review returns `VERDICT: FAIL` (re-runs the entire feature+test cycle at next level)

### Change iteration and tool-call budgets

```yaml
feature:
  max_tokens: 8192        # max tokens per LLM response
  max_tool_calls: 40      # hard cap on total tool calls per agent run (prevents runaway loops)

review:
  max_iterations: 8       # max LLM turns before capability escalation
  max_tool_calls: 8       # review doesn't need many — read diff, run tests once
```

Raising `max_tool_calls` on the feature agent is useful for large codebases where the agent needs many `search_files` calls to orient itself. Lowering it cuts cost on simple tasks.

### Change temperature

```yaml
feature:
  temperature: 0.2   # a little creativity for code generation
test:
  temperature: 0.1   # more deterministic for test writing
review:
  temperature: 0.0   # zero-temperature for consistent verdicts
```

---

## Trying free models

OpenRouter offers many models at `$0/token`. Append `:free` to any model string:

```yaml
feature:
  model: qwen/qwen3.6-plus:free
  fallback_chain:
    - openrouter/z-ai/glm-5.1:free
    - openrouter/anthropic/claude-sonnet-4-6    # paid fallback if free tiers fail
```

**Practical notes:**
- Free-tier models have stricter rate limits — expect `ProviderRateLimitError` under load, which the harness handles automatically by falling through the chain
- Not all models are available `:free` — check the OpenRouter models page
- `qwen/qwen3.6-plus` (without `:free`) is already very cheap — use free tiers mainly for exploration, not production runs

### Experimenting with a new model without risk

Add it as a new fallback step — it only activates if the primary model fails:

```yaml
feature:
  model: qwen/qwen3.6-plus
  fallback_chain:
    - openrouter/your-new-model-here    # ← test here first
    - openrouter/z-ai/glm-5.1
    - openrouter/anthropic/claude-sonnet-4-6
```

Or make it the primary and move qwen to the chain:

```yaml
feature:
  model: your-new-model-here
  fallback_chain:
    - openrouter/qwen/qwen3.6-plus      # reliable fallback
    - openrouter/anthropic/claude-sonnet-4-6
```

---

## Credit monitoring

All inference runs through OpenRouter. The harness tracks spend automatically.

### Check balance

```bash
python3 orchestrator/main.py credits
```

Output:

```
OpenRouter credits: used $1.24, remaining $18.76 of $20.00 total
  used:      $1.2437
  remaining: $18.76
  total:     $20.00
```

### Automatic monitoring

- **At startup:** balance is logged and sent to Telegram
- **Low-balance warning:** Telegram notification when remaining drops below `$2.00` (default)
- The threshold is `LOW_OPENROUTER_CREDITS_THRESHOLD` in `providers/openrouter_credits.py`

### Two OpenRouter keys

The system uses two separate keys:

| Key | Purpose |
|---|---|
| `OPENROUTER_API_KEY` | Inference — used by all provider calls |
| `OPENROUTER_MANAGEMENT_KEY` | Credit monitoring — read-only account balance queries via `/api/v1/credits` |

If you only have one key, set both to the same value. The management key is only used for balance reads.

---

## The arena driver — batch testing without Telegram

`scripts/arena_drive.py` runs the full pipeline against an external repo with no human interaction. Used for iterative harness development — run a task, see what breaks, fix it, repeat.

```bash
python scripts/arena_drive.py "Add a utils/greet.py module with greet(name: str) -> str"
```

### Options

```bash
# Custom session ID (useful for finding the branch later)
python scripts/arena_drive.py --session-id my-run-01 "Add feature X"

# Auto-approve everything (including commits — careful)
python scripts/arena_drive.py --approve-all "Add feature X"

# Custom arena path via env var
ARENA_PATH=C:/path/to/repo python scripts/arena_drive.py "..."
```

### Credit guards

The arena driver has two hard stops to prevent runaway spend:

| Guard | Default | Purpose |
|---|---|---|
| `SPEND_CAP_USD` | `$1.50` | Cumulative arena session spend ceiling |
| `CREDIT_FLOOR_USD` | `$8.00` | Never let account balance drop below this |

Both are constants at the top of `scripts/arena_drive.py` — edit them for your budget.

### Metrics

Every session is appended to `runtime/arena_metrics.jsonl`:

```json
{"session_id": "arena-1234567890", "task": "Add utils/greet.py...", "status": "passed",
 "pipeline_duration_s": 47.2, "spend_usd": 0.0034, "agents_run": 3}
```

View the trend over multiple sessions:

```python
import json
from pathlib import Path

lines = Path("runtime/arena_metrics.jsonl").read_text(encoding="utf-8").splitlines()
for line in lines:
    m = json.loads(line)
    print(f"{m['session_id']:30s} {m['status']:12s} ${m['spend_usd']:.4f}  {m['pipeline_duration_s']:.0f}s")
```

---

## Audit log viewer

A local web UI for seeing exactly what agents did, in real time.

```bash
python3 audit_log_viewer/server.py
# Then open http://localhost:7474
```

| View | What it shows |
|---|---|
| Dashboard | Tool-usage bar chart, stats, recent activity |
| Audit Log | Every tool call — agent, tool, input, output, timestamp. Searchable, CSV export. |
| Timeline | Chronological sequence across all agents |
| State File | Live `runtime/agent_state.json` — sessions, checkpoints, pending approvals |
| Server Log | Last 500 lines of `runtime/serve.log` with level filter |
| File Browser | Browse any file under `runtime/` |

The server reads `runtime/` files on every request — just refresh to see the latest state. No extra dependencies.

Custom port: `python3 audit_log_viewer/server.py --port 8080`

---

## Console mode — local development and CI

Console mode lets you drive the harness entirely from the terminal without Telegram. This is the fastest way to iterate on prompts, test a new model, or run the harness in CI.

```bash
python3 orchestrator/main.py serve --mock
```

You get a `>>` prompt. Type a task and press Enter:

```
>> Add a function that reverses a string
```

Approval requests appear inline:

```
APPROVAL NEEDED
Agent:   feature
Action:  write_file
Detail:  {"path": "utils/string_utils.py", ...}

Reply:   APPROVE A1B2C3D4
      or DENY    A1B2C3D4

>> APPROVE A1B2C3D4
```

All agent notifications and results print to stdout. No Telegram credentials needed.

---

## Manual CLI commands

```bash
# Check OpenRouter credit balance
python3 orchestrator/main.py credits

# Run the review agent on a specific branch (no Telegram message needed)
python3 orchestrator/main.py review --branch feature/my-branch --session local

# Trigger staging deploy (Phase 2+, requires approval)
python3 orchestrator/main.py deploy staging
```

---

## Advanced tuning

### Adjusting the NEEDS_CHANGES retry limit

In `orchestrator/agent_runner.py`, find:

```python
NEEDS_CHANGES_MAX_RETRIES = 2
```

Increasing this gives the feature agent more chances to fix issues at the same model level before escalating to a more expensive model. The trade-off is cost — each retry re-runs feature + test + review.

### Adjusting the approval timeout

In `.env`:

```bash
APPROVAL_TIMEOUT_SECONDS=3600   # 60 minutes instead of 30
```

Useful if you're away from your phone and don't want sessions to abort.

### Log level

```bash
LOG_LEVEL=DEBUG python3 orchestrator/main.py serve
```

`DEBUG` shows every provider call, tool execution, and message in the context window. Useful for diagnosing why an agent is looping or failing.

### Changing the workspace base directory

```bash
WORKSPACE_BASE=/tmp/harness-workspaces python3 orchestrator/main.py serve
```

Worktrees and clones land here instead of `workspaces/`. Useful on machines with limited space on the primary drive.

### System prompts

Each agent's personality and constraints are in `agents/prompts/`. Edit these when agents produce wrong output — these are the highest-leverage levers for quality:

| File | Agent | Key constraint |
|---|---|---|
| `feature_system.md` | feature | Implement exactly what's asked; stop on ambiguity |
| `test_system.md` | test | Only write test files; never touch source |
| `review_system.md` | review | Output `VERDICT: PASS/NEEDS_CHANGES/FAIL`; never write files |
| `devops_system.md` | devops | Dry-run first; never deploy production without approval token in context |

The prompts use the two-audience standard (readable by humans and agents alike). When editing, keep that in mind: an agent with no prior context should be able to read the prompt and act correctly without asking follow-up questions.

---

## Troubleshooting

**Bot doesn't respond to messages**
- Check `ALLOWED_TELEGRAM_USER_IDS` includes your Telegram user ID
- Check the logs from `python3 orchestrator/main.py serve` — the error is usually there

**`ProviderTokenLimitError` in logs**
- Normal — context window exceeded on the current model; the harness retries with the next provider automatically
- If all providers fail, check your API keys and account quotas

**`ProviderCapabilityError: Empty choices` in logs**
- The model returned a 200 OK with no output (Alibaba/GLM rate limiting quirk)
- Handled automatically — the harness falls through to the next chain entry

**Feature agent makes 40 tool calls and stops**
- Hit the `max_tool_calls: 40` hard cap
- Raise the cap in `config/agents.yaml`, or investigate why the agent is looping (check the audit log)

**Review returns `NEEDS_CHANGES` three times in a row**
- Two retries exhausted — harness falls through to the next FAIL escalation path
- Check the blocking issues in the audit log; they should tell you what the agent couldn't fix
- Often means the task description was ambiguous — rephrase and try again

**Approval request expired**
- Default timeout is 30 minutes — increase `APPROVAL_TIMEOUT_SECONDS` in `.env`
- On expiry, the agent aborts cleanly; re-send the task to start a new session

**`ModuleNotFoundError`**
- Ensure you ran `pip install -r requirements.txt`
- Ensure `PYTHONPATH=.` is set (included in `.env.example`)

**Playwright screenshot fails**
- Run `playwright install chromium --with-deps`
- On headless servers: ensure Xvfb or similar display is available

**Credit display shows `$0.00`**
- Make sure `OPENROUTER_API_KEY` (not just `OPENROUTER_MANAGEMENT_KEY`) is in `.env`
- The balance endpoint `/api/v1/credits` is per-account, not per-key — it requires the inference key
