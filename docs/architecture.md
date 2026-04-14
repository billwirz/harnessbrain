# Architecture

## High-level data flow

Two bridge modes are supported. Choose at startup:

```
# Production — real Telegram
python3 orchestrator/main.py serve

# Local debug / CI — no credentials needed
BRIDGE_MODE=console python3 orchestrator/main.py serve
python3 orchestrator/main.py serve --mock
```

```
Telegram (phone)               OR   stdin (console mode)
     │  text message or APPROVE/DENY  │  typed at >> prompt
     ▼                                ▼
bridge/bot.py                  bridge/mock_telegram.py
(TelegramBot: long-polling)    (ConsoleTelegramBot: stdin reader)
     │                                │
     └──────────────┬─────────────────┘
                    ▼
bridge/router.py           ← validates sender, detects approval replies,
     │                        routes new tasks to planner
     ▼
orchestrator/task_planner.py  ← calls claude-haiku to decompose the
     │                           message into an ordered task list
     ▼
orchestrator/agent_runner.py  ← drives each specialist agent to completion
     │  execute_task_list()     via the agentic loop; handles fallback chain
     │
     ├── feature agent ──► providers/ ──► tools/ (write code)
     ├── test agent    ──► providers/ ──► tools/ (write tests)
     ├── review agent  ──► providers/ ──► tools/ (diff + screenshot)
     └── devops agent  ──► providers/ ──► tools/ (deploy — Phase 2+)
          │
          │  approval-gated tools pause here
          ▼
     orchestrator/approval_gate.py
          │  sends APPROVAL NEEDED via TelegramClient (prod)
          │                       or MockTelegramClient (console → stdout)
          │  suspends on asyncio.Future
          ▼
     User replies APPROVE/DENY → bridge/router.py → resolve_approval()
     (via Telegram message in prod, or typed at >> prompt in console mode)
          │
          └── agent loop resumes or aborts
```

## Components

### `bridge/`

| File | Role |
|---|---|
| `bot.py` | Starts Telegram long-polling via `python-telegram-bot`. No public URL needed. |
| `router.py` | Classifies messages: approval reply → `approval_gate.resolve_approval()`, otherwise → `task_planner.plan()`. Accepts optional `telegram_client` injection for mock mode. |
| `telegram_client.py` | Sends text and photos back to the user. Splits messages >4096 chars automatically. |
| `mock_telegram.py` | **Local/test bridge.** `MockTelegramClient` prints to stdout + records messages for assertions. `ConsoleTelegramBot` reads from stdin. Activated via `BRIDGE_MODE=console` or `--mock`. |
| `schemas.py` | `InboundMessage` Pydantic model; parses `telegram.Update` into a provider-agnostic struct. |
| `policy.py` | Sender allowlist (`ALLOWED_TELEGRAM_USER_IDS`) + rate limiting (10 msg/hr per sender). |

### `orchestrator/`

| File | Role |
|---|---|
| `main.py` | Entry point. `serve` starts the Telegram bot; CLI subcommands (`review`, `deploy`, `workspaces`) for manual triggers. |
| `task_planner.py` | Sends the raw Telegram message to `claude-haiku` and gets back a JSON list of `{agent, description, depends_on}` tasks. Filters out `devops` tasks in Phase 1. |
| `agent_runner.py` | The agentic loop. For each task: picks a provider from the fallback chain, calls `provider.complete()` in a loop until `end_turn`, executes tool calls, handles approval gates. Max 20 iterations per agent. Sets `WORKSPACE_ROOT` contextvar before each session so all tools operate on the correct directory. |
| `workspace_manager.py` | Per-session workspace lifecycle. Local git repos get an isolated `git worktree` on a fresh `agent/<session_id>` branch under `workspaces/`. Clone URLs are cloned first. Plain (non-git) directories are used directly. `teardown()` removes the worktree and branch on session completion. |
| `approval_gate.py` | HITL gate. Generates an 8-char token, sends to Telegram, suspends on `asyncio.Future`. `resolve_approval(token, bool)` is called by the router when the user replies. 30-min timeout. |
| `context_manager.py` | Isolated `AgentContext` per `(session_id, agent_name)`. Each agent sees only its own message history. Cleared between Telegram sessions. |
| `state_store.py` | In-flight task state for the current session — approval tokens, mid-run flags. Keyed `{session_id → {key → value}}`, persisted to `runtime/agent_state.json`. Ephemeral: only meaningful while a session is running. Swappable for DynamoDB in Phase 2. |
| `memory.py` | Persistent session history across runs. `record_session()` appends an outcome record to `runtime/memory/sessions.jsonl` after every run. `format_context_for_agent()` reads the last N records and returns a text block injected into agent system prompts so agents know what models and approaches have worked before. `get_pass_rate()` is used by the `stats` CLI subcommand. |
| `audit_hook.py` | Append-only tool-call audit trail to `runtime/agent_audit.jsonl`. Fired by `.claude/settings.json` `PreToolCall`/`PostToolCall` hooks — currently wired for **Bash tool calls only**. Nothing in the harness reads this file; it is for human inspection only. |

### `providers/`

Each provider adapter implements `LLMProvider.complete()` and returns a normalised `ProviderResponse` with `stop_reason`, `text`, and `tool_calls` (list of `ToolUseBlock`). This means `agent_runner.py` is completely provider-agnostic.

| File | Provider | Notes |
|---|---|---|
| `openrouter_provider.py` | OpenRouter | All active agents; unified gateway to 100+ models via OpenAI-compatible API |
| `openrouter_credits.py` | OpenRouter management API | Credit monitoring via `OPENROUTER_MANAGEMENT_KEY` |
| `gemini_provider.py` | Google Gemini | Experimental; not in any active chain |
| `mistral_provider.py` | Mistral AI | Experimental; not in any active chain |

**Fallback chain:** `agent_runner.py` iterates `config/agents.yaml → fallback_chain`. On `ProviderTokenLimitError` or `ProviderRateLimitError`, it trims the context to the last 3 messages and retries with the next provider. All active entries are `openrouter/*` so credit usage is fully visible. See [providers.md](providers.md) for details.

### `tools/`

All tool handlers are `async` functions registered in `tools/__init__.py`. The `TOOL_REGISTRY` maps names to callables; `TOOL_SCHEMAS` holds Anthropic-format JSON schemas (converted to OpenAI format automatically for OpenRouter/Gemini/Mistral).

| Tool | Phase | Notes |
|---|---|---|
| `read_file` | 1 | Path-sandboxed to active `WORKSPACE_ROOT` (defaults to `PROJECT_ROOT`) |
| `write_file` | 1 | **Requires approval** |
| `search_files` | 1 | Recursive search within `WORKSPACE_ROOT` |
| `delete_file` | 1 | **Requires approval** |
| `run_shell` | 1 | Read-only allowlist in Phase 1; full access in Phase 2. `cwd` is `WORKSPACE_ROOT`. |
| `git_status`, `git_diff` | 1 | Always allowed. Run in `WORKSPACE_ROOT`. |
| `git_commit`, `git_push` | 1 | **Require approval**. Commit/push against the workspace repo. |
| `take_screenshot` | 1 | Playwright headless Chromium → PNG saved to `runtime/screenshots/` |
| `aws_deploy` | 2+ | CDK diff always; full deploy **requires approval** |

### `agents/prompts/`

System prompts that define each agent's behaviour, constraints, and output format. These are the most important levers for tuning agent quality — edit them when agents produce wrong output.

| Prompt | Key constraint |
|---|---|
| `feature_system.md` | Implement exactly what's asked, nothing more. Stop on ambiguity. |
| `test_system.md` | Only write test files. Never touch source code. |
| `review_system.md` | Output structured `VERDICT: PASS/NEEDS_CHANGES/FAIL`. Never write files. |
| `devops_system.md` | Always dry-run first. Never deploy production without approval token in context. |

### `config/`

| File | What to edit |
|---|---|
| `agents.yaml` | Change models, add to `fallback_chain`, adjust `max_tokens`, enable/disable tools per agent |
| `policy.yaml` | Change rate limits, approval timeout, phase gates |

### `runtime/` — generated files (not committed)

All runtime state and logs land here. The directory is created on first run.

```
runtime/
├── agent_state.json          ← live session state (state_store.py)
├── agent_audit.jsonl         ← append-only tool-call log (audit_hook.py)
├── memory/
│   ├── sessions.jsonl        ← completed session outcomes (memory.py)
│   └── harness_notes.md      ← free-form human-readable notes (memory.py)
└── screenshots/              ← PNGs from take_screenshot tool
```

The three persistence layers serve different purposes and should not be confused:

| File | Layer | Written by | Read by | Lifetime |
|---|---|---|---|---|
| `agent_state.json` | In-flight state | `state_store.py` | `agent_runner`, `approval_gate` | Current session only |
| `memory/sessions.jsonl` | Session history | `memory.record_session()` | `memory.format_context_for_agent()` | Forever — grows across runs |
| `agent_audit.jsonl` | Observability | `audit_hook.py` | Humans only | Forever — never read by code |

### `infra/` (Phase 2+)

AWS CDK stacks. Not needed for Phase 1 local operation.

| Stack | What it deploys |
|---|---|
| `StorageStack` | DynamoDB (task state), S3 (screenshots/artifacts, 30-day expiry) |
| `ApiStack` | API Gateway + Lambda wrapping the bridge (for webhook-mode deployment) |

## Workspace isolation

By default, agents operate in `PROJECT_ROOT` — the harness's own directory. To target an external project, prefix your Telegram message with the repository path or URL.

### Message format

```
repo: ~/projects/my-saas       add a user settings page
project: /abs/path/to/repo  —  fix the login bug
@~/myapp:                       implement OAuth
target: https://github.com/org/repo   add unit tests
```

The prefix is stripped before the task planner sees the message. Agents receive the task text only; the workspace location is injected into their system prompt as **Workspace root: `/path/...`**.

### Lifecycle

```
1. bridge/router.py         — _parse_target() extracts path/URL from message
                                ↓
2. workspace_manager.setup() — resolves the target:
     git repo   → git worktree add workspaces/<session_id>/ -b agent/<session_id>
     clone URL  → git clone → workspaces/clones/<session_id>/ → then worktree
     plain dir  → used directly (sandboxed, no worktree)
                                ↓
3. agent_runner.py           — sets WORKSPACE_ROOT contextvar for the session
                                ↓
4. tools/                    — all file/git/shell calls use WORKSPACE_ROOT.get()
                                ↓
5. session ends              — workspace_manager.teardown() removes worktree + branch
```

### Directory layout

```
workspaces/
├── <session_id>/           ← isolated worktree (git repo targets)
│   └── ...                    agents' working copy; own branch, own index
└── clones/
    └── <session_id>/       ← full clone (URL targets); worktree created from here
```

### What each target type gets

| Target | Isolation | Branch |
|---|---|---|
| Local git repo | Dedicated worktree in `workspaces/<session_id>/` | `agent/<session_id>` (new) |
| Clone URL | Cloned to `workspaces/clones/<session_id>/`, then worktree | `agent/<session_id>` (new) |
| Plain directory (non-git) | Operates directly in the directory | n/a |

### `tools/context.py` — the glue

```python
WORKSPACE_ROOT: ContextVar[Path] = ContextVar("workspace_root", default=PROJECT_ROOT)
```

`agent_runner.execute_task_list()` sets this before starting a session's tasks and resets it on completion. Because it is a `ContextVar`, it is scoped to the asyncio task — future concurrency support (Phase 3) will naturally isolate sessions from each other without any additional locking.

---

## Key design decisions

**Why polling instead of a webhook?**
Polling requires no public URL, no port forwarding, no ngrok. The bot runs on a home PC and pulls from Telegram's servers. For Phase 2 Lambda deployment, `bridge/bot.py` can be replaced with a webhook handler.

**Why isolated agent contexts?**
Each `(session_id, agent_name)` pair gets its own message history. The test agent never sees the feature agent's tool calls. This prevents context confusion, keeps token costs bounded, and makes agent behaviour predictable.

**Why asyncio Future for approvals?**
The approval gate suspends the entire agentic loop cleanly without polling. When the user replies, `resolve_approval()` sets the Future and the loop resumes exactly where it left off. The 30-minute timeout is cancellable.

**Why separate `providers/` from `orchestrator/`?**
Provider-specific code (schema conversion, error mapping, SDK imports) is fully isolated. Adding a new provider (e.g. Cohere, Ollama) requires only a new file in `providers/` — `agent_runner.py` is untouched.

**Why `contextvars` for `WORKSPACE_ROOT` instead of passing it as a parameter?**
Tool handlers are async functions registered in a flat `TOOL_REGISTRY` with fixed JSON schemas. Threading a `workspace_root` through every tool call would require schema changes, breaking all existing provider adapters. A `ContextVar` is set once per session before the agentic loop starts and is automatically scoped to that asyncio task — tools read it at call time, not import time. Backwards-compatible: sessions without a target repo see the default `PROJECT_ROOT` unchanged.

**Why git worktrees instead of branches?**
A branch checkout (`git checkout -b`) is a shared working tree — two agents on different branches would still stomp each other's uncommitted changes. A worktree creates a *separate directory* per session, so two concurrent sessions have completely independent working trees even when targeting the same repository. Cleanup is explicit (`git worktree remove`) with no dangling state.
