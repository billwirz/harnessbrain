# Local Setup & Running

## Prerequisites

- **Python 3.11+** — check with `python3 --version`
- **pip** — comes with Python
- **git** — for the tools layer to function
- A **Telegram account** — to create the bot and receive messages
- An **OpenRouter API key** — minimum requirement to run Phase 1 (all agents route through OpenRouter)

Optional:
- OpenRouter management key — enables credit balance monitoring (`OPENROUTER_MANAGEMENT_KEY`)
- Google Gemini API key — experimental, not in any active chain
- Mistral AI API key — experimental, not in any active chain

---

## 1. Clone and install

```bash
git clone https://github.com/billwirz/claudetest2.git
cd claudetest2
make install
```

This runs `pip install -r requirements.txt` and `playwright install chromium` (the browser binaries needed for the screenshot tool). Playwright separates these intentionally — the Python package and the ~175MB browser download are two distinct steps that `pip` can't combine.

If you don't have `make`:

```bash
pip install -r requirements.txt
playwright install chromium
```

---

## 2. Create your Telegram bot (2 minutes)

**Step 1 — Create the bot:**
1. Open Telegram and search for `@BotFather`
2. Send `/newbot`
3. Follow the prompts (choose any name and username)
4. Copy the token — it looks like `123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ`

**Step 2 — Find your user ID:**
1. Search for `@userinfobot` on Telegram
2. Send it any message
3. It replies with your numeric user ID, e.g. `123456789`

---

## 3. Configure environment

```bash
cp .env.example .env
```

Open `.env` and fill in at minimum:

```bash
# Required
OPENROUTER_API_KEY=sk-or-...
TELEGRAM_BOT_TOKEN=123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ
TELEGRAM_ADMIN_CHAT_ID=123456789
ALLOWED_TELEGRAM_USER_IDS=123456789   # Your user ID — prevents others using your bot
```

For credit monitoring, also add:

```bash
OPENROUTER_MANAGEMENT_KEY=...         # From openrouter.ai/keys — separate from inference key
LOW_OPENROUTER_CREDITS_THRESHOLD=2.0  # USD — Telegram warning when balance drops below this
```

---

## 4. Run the bot

```bash
python3 orchestrator/main.py serve
```

You should see:

```
INFO  orchestrator.main: Starting Telegram bot (polling)…
INFO  telegram.ext.Application: Application started
```

Send your bot a message on Telegram — you'll see it in the logs and get a response back.

---

## 5. Test the setup

Send your bot: `hello`

The task planner will decompose it and the orchestrator will respond. For a real task:

```
Add a Python function that validates email addresses using a regex. Include a docstring.
```

The feature agent will write the code, the test agent will write tests, and the review agent will review the diff. Each step sends a status update to your Telegram.

When the feature agent wants to write a file, you'll receive:

```
APPROVAL NEEDED
Agent:   feature
Action:  write_file
Detail:  {"path": "src/validators.py", ...}

Reply:   APPROVE A1B2C3D4
      or DENY    A1B2C3D4
```

Reply `APPROVE A1B2C3D4` to allow it to proceed.

---

## 6. Target an external project

To make agents work on a different repository instead of the harness itself, prefix your Telegram message with the target:

```
repo: ~/projects/my-saas  add a user settings page
project: /abs/path/to/repo — fix the login bug
target: https://github.com/org/repo  add unit tests
```

The system will:
1. Create an isolated `git worktree` of the target repo under `workspaces/<session_id>/` on a fresh `agent/<session_id>` branch
2. Point all agent file, git, and shell tools at that directory
3. Inject the workspace path into each agent's system prompt
4. Remove the worktree and branch when the session completes

For clone URLs, the repo is cloned to `workspaces/clones/<session_id>/` first. Plain (non-git) directories are used directly without a worktree.

To list active workspaces from the terminal:

```bash
python3 orchestrator/main.py workspaces
```

---

## 7. Manual commands (without Telegram)

You can trigger agents directly from the terminal:

```bash
# Run the review agent on the current branch
python3 orchestrator/main.py review --branch feature/my-branch --session local

# Trigger a staging deploy (Phase 2+)
python3 orchestrator/main.py deploy staging
```

---

## Environment variable reference

| Variable | Required | Description |
|---|---|---|
| `OPENROUTER_API_KEY` | Yes | OpenRouter inference key — all active agents route through OpenRouter |
| `TELEGRAM_BOT_TOKEN` | Yes | From @BotFather |
| `TELEGRAM_ADMIN_CHAT_ID` | Yes | Your Telegram numeric user ID |
| `ALLOWED_TELEGRAM_USER_IDS` | Recommended | Comma-separated allowlist; leave empty to allow anyone (not safe) |
| `OPENROUTER_API_KEY` | No | Enables fallback to OpenRouter models |
| `OPENROUTER_MANAGEMENT_KEY` | No | Separate management key for credit monitoring. Get it from openrouter.ai/keys. |
| `LOW_OPENROUTER_CREDITS_THRESHOLD` | No | USD threshold for low-balance Telegram warnings (default: `2.0`). Set to `0` to disable. |
| `GEMINI_API_KEY` | No | Enables direct Gemini fallback |
| `MISTRAL_API_KEY` | No | Enables direct Mistral fallback |
| `PHASE` | No | `1` (default) or `2`. Controls which agents and tools are active. |
| `AGENTS_CONFIG` | No | Path to agents config (default: `config/agents.yaml`) |
| `PROJECT_ROOT` | No | Default root directory for file tools when no workspace target is given (default: `.`) |
| `WORKSPACE_BASE` | No | Parent directory for per-session git worktrees and clones (default: `./workspaces`) |
| `APPROVAL_TIMEOUT_SECONDS` | No | Approval gate timeout (default: `1800` = 30 min) |
| `SCREENSHOT_DIR` | No | Where screenshots are saved (default: `runtime/screenshots`) |
| `STATE_FILE` | No | Task state persistence file (default: `runtime/agent_state.json`) |
| `AUDIT_LOG` | No | Tool call audit log (default: `runtime/agent_audit.jsonl`) |

---

## Upgrading to Phase 2

Phase 2 enables the devops agent, git commits/pushes, and AWS deployments.

1. Set `PHASE=2` in `.env`
2. Add AWS credentials: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`
3. Add `STAGING_URL` pointing to your deployed API
4. Add GitHub Actions secrets — see [workflows.md](workflows.md)
5. Deploy the CDK stacks:
   ```bash
   cd infra
   cdk deploy StorageStack
   cdk deploy ApiStack
   ```

---

## Troubleshooting

**Bot doesn't respond**
- Check `TELEGRAM_BOT_TOKEN` is correct
- Check `ALLOWED_TELEGRAM_USER_IDS` includes your user ID
- Check the logs — `python3 orchestrator/main.py serve` outputs to stdout

**`ProviderTokenLimitError` in logs**
- Normal — the system automatically retries with the next provider in the fallback chain
- If all providers fail, check your API keys and quotas

**Playwright screenshot fails**
- Run `playwright install chromium --with-deps`
- On headless servers, ensure Xvfb or similar is available

**`ModuleNotFoundError`**
- Ensure you ran `pip install -r requirements.txt`
- Ensure `PYTHONPATH=.` is set (the `.env.example` includes this via `.claude/settings.json`)
