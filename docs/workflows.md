# GitHub Actions Workflows

## Overview

There are two workflows. Neither runs automatically in normal usage — they're triggered either by code pushes or manually by the orchestrator.

| Workflow | File | When it runs |
|---|---|---|
| Agent Code Review | `agent-review.yml` | On every push to a non-`main` branch, or on PR open/sync |
| Staging Deploy | `staging-deploy.yml` | Manually, triggered by the devops agent (Phase 2+) |

---

## `agent-review.yml` — Agent Code Review

### What it does

1. Checks out the branch
2. Installs Python dependencies and Playwright
3. Runs `pytest` (failures don't block the workflow — they're reported)
4. Runs the **review agent** against the branch diff via `python3 orchestrator/main.py review`
5. The review agent produces a `VERDICT: PASS / NEEDS_CHANGES / FAIL` report
6. If screenshots were taken, they're uploaded as workflow artifacts
7. The review summary is sent to your Telegram

### When to use it

It runs automatically on every feature branch push — you get a Telegram message when the review completes. This means every commit gets an AI code review without you asking for one.

### Required GitHub secrets

Go to **Settings → Secrets and variables → Actions** and add:

| Secret | Value |
|---|---|
| `ANTHROPIC_API_KEY` | Your Anthropic API key |
| `OPENROUTER_API_KEY` | Your OpenRouter API key (for fallback models) |
| `TELEGRAM_BOT_TOKEN` | Your bot token from @BotFather |
| `TELEGRAM_ADMIN_CHAT_ID` | Your numeric Telegram user ID |

---

## `staging-deploy.yml` — Staging Deploy (Approval-Gated)

### What it does

This workflow has two jobs that run sequentially:

**Job 1: `cdk-diff`**
1. Configures AWS credentials
2. Runs `cdk diff` against the target stack
3. Sends the diff output to your Telegram so you can review what will change
4. Proceeds to Job 2

**Job 2: `deploy`**
1. Runs `cdk deploy` against the target stack
2. Runs a health check against `STAGING_URL/health`
3. Sends the deploy result (success or failure) to your Telegram

### How it's triggered

The devops agent (Phase 2+) triggers this workflow via the GitHub API after receiving an approval token from you. The workflow is not meant to be triggered manually by humans — the agent handles that.

The flow is:
```
You send "deploy to staging" in Telegram
    → orchestrator routes to devops agent
    → devops agent runs cdk diff
    → sends diff to your Telegram
    → you reply APPROVE <token>
    → devops agent triggers this workflow via GitHub API
    → cdk deploy runs
    → health check runs
    → result sent to Telegram
```

### Required GitHub secrets

In addition to the review workflow secrets, also add:

| Secret | Value |
|---|---|
| `AWS_ACCESS_KEY_ID` | AWS access key for CDK deployments |
| `AWS_SECRET_ACCESS_KEY` | AWS secret key |
| `STAGING_URL` | Base URL of your deployed staging API (e.g. `https://abc123.execute-api.us-east-1.amazonaws.com/prod`) |

### GitHub environment

The `deploy` job uses the `staging` GitHub environment. Create it in **Settings → Environments → New environment → staging**. You can optionally add required reviewers here as an extra approval layer.

---

## Adding secrets

1. Go to your repo on GitHub
2. **Settings → Secrets and variables → Actions**
3. Click **New repository secret**
4. Add each secret listed above

Secrets are available in workflows as `${{ secrets.SECRET_NAME }}`.

---

## Workflow permissions

The review workflow needs `pull-requests: write` to post review comments. This is set in the workflow file — no manual configuration needed.

---

## Disabling workflows

To disable a workflow without deleting it:
- Go to **Actions → (workflow name) → ... → Disable workflow**

To skip the review workflow on a specific push:
```bash
git commit -m "chore: update docs [skip ci]"
```

---

## Phase 1 note

In Phase 1, the staging deploy workflow exists in the repo but won't be triggered by the orchestrator (devops agent is disabled). You can still trigger it manually from the GitHub Actions UI for testing.
