# Agent Coding Pyramid

A self-hosted, phone-supervised multi-agent coding system. Send tasks from Telegram, agents build software, screenshots come back to your phone for review. All destructive actions require your approval before they run.

---

> **Built with Claude Code**
> This project was designed and built almost entirely using [Claude Code](https://claude.ai/code) — Anthropic's agentic coding CLI. The system architecture, every module, and this README were produced through an iterative dialogue between a human and Claude Code acting as lead engineer, architect, and reviewer.

> **Use at your own risk**
> This software runs autonomous agents that read files, execute shell commands, make git commits, and can interact with external services. It is experimental. The authors accept no liability for data loss, unintended changes to your codebase, API costs, or any other consequences of running this software. Review the [approval gate](docs/architecture.md) configuration carefully before use.

Licensed under the [Apache License 2.0](LICENSE).

---

```
You (Telegram)
     |
  bridge/          ← receives messages, validates, routes
     |
orchestrator/      ← plans tasks, runs agentic loop, manages approvals
     |
 agents (4x)       ← feature · test · review · devops
     |
providers/         ← Anthropic · OpenRouter · Gemini · Mistral (auto-fallback)
     |
  tools/           ← file · shell · git · screenshot · AWS
```

## Quick start

```bash
# 1. Install dependencies
pip install -r requirements.txt
playwright install chromium

# 2. Configure
cp .env.example .env
# Fill in TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_CHAT_ID, ANTHROPIC_API_KEY (minimum)

# 3. Run
python3 orchestrator/main.py serve
```

Then send any message to your Telegram bot and the system responds.

**To work on a different project** (not the harness itself), prefix your message with the target:

```
repo: ~/projects/my-saas  add a user settings page
project: /abs/path/to/repo — fix the login bug
target: https://github.com/org/repo  add unit tests
```

Agents will work in an isolated git worktree of that project on a fresh branch. The harness is untouched.

**[Full user guide →](docs/user_guide.md)** — running modes, workspace isolation, tweaking models, credit monitoring, the arena driver, and more.

## Documentation

| Doc | What it covers |
|---|---|
| [User guide](docs/user_guide.md) | **Start here after setup** — modes, workspace isolation, model tuning, arena driver |
| [Purpose & overview](docs/purpose.md) | What this system does, who it's for, the supervision model |
| [Architecture](docs/architecture.md) | Component breakdown, data flow, approval gate, provider fallback |
| [Local setup](docs/setup.md) | Installation, API keys, Telegram bot creation, running the app |
| [GitHub workflows](docs/workflows.md) | What the CI/CD pipelines do and what secrets they need |
| [Testing](docs/testing.md) | Test structure, how to run, coverage strategy |
| [Providers & models](docs/providers.md) | Multi-provider fallback chain, adding new providers |

## Project structure

```
bridge/          Telegram bridge: policy, routing, workspace target parsing
orchestrator/    Core harness: agentic loop, task planner, approval gate, workspace manager
providers/       LLM provider adapters: Anthropic, OpenRouter, Gemini, Mistral
tools/           Tool implementations: file, shell, git, screenshot, AWS
agents/prompts/  System prompts for each specialist agent
config/          agents.yaml (models + fallback chains), policy.yaml
infra/           AWS CDK stacks (Phase 2+)
workspaces/      Per-session git worktrees (created at runtime, gitignored)
.github/         CI/CD workflows
tests/           Unit test suite
```

## Audit Log Viewer

A local web UI for inspecting what the agents are doing in real time.

```bash
# Run alongside the orchestrator (separate terminal)
python3 audit_log_viewer/server.py

# Custom port
python3 audit_log_viewer/server.py --port 8080
```

Open **http://localhost:7474** in your browser.

| View | What it shows |
|---|---|
| Dashboard | Stats, tool-usage bar chart, recent activity |
| Audit Log | Searchable/filterable table of every tool call, CSV export |
| Timeline | Chronological tool call sequence |
| State File | Live `agent_state.json` — sessions, checkpoints, pending approvals |
| Server Log | Last 500 lines of `runtime/serve.log` with level filter |
| File Browser | Browse and view any file in `runtime/` |

The server reads `runtime/` files on every request — just refresh to see the latest state. No extra dependencies beyond what `requirements.txt` already installs.

## Build phases

| Phase | What's active |
|---|---|
| **1** (current) | Telegram bridge · feature · test · review agents · read-only orchestrator |
| **2** | devops agent · GitHub Actions CI · staging deploys |
| **3** | Production deploys · scheduling · memory |

Set `PHASE=2` in `.env` to unlock Phase 2 features.
