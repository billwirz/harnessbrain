# Purpose & Overview

## What this is

A self-hosted software-building system you supervise from your phone. You send a task in Telegram ("add a login page", "fix the failing test", "deploy to staging"), a pyramid of AI agents executes it, and results — including screenshots — come back to your phone for review.

You are always in the loop. Nothing destructive happens without an explicit `APPROVE <token>` reply from you.

## The core idea

Most AI coding tools run in an IDE, on your laptop, in one session. This system is different:

- **Always available** — runs on your gaming PC, you control it from your phone anywhere
- **Multi-agent** — specialist agents for coding, testing, reviewing, and deploying, each with a focused prompt and limited tool access
- **Multi-provider** — if one model hits a token or rate limit, the system automatically retries with the next provider in the fallback chain
- **Supervised** — every write, commit, push, or deploy requires your explicit approval via Telegram before it executes
- **Phased** — conservative Phase 1 now (read-only orchestrator, three agents), full CI/CD and AWS deployment unlocked in Phase 2

## Who it's for

- Developers who want to delegate routine coding tasks to agents while staying in control
- Anyone who wants to build software from their phone without being at a computer
- People who want a cost-conscious setup: route cheap tasks through free/low-cost models, expensive tasks through more capable ones

## The supervision model

```
You send a message → Telegram → Bridge → Orchestrator
                                              |
                              Plans the work, picks agents
                                              |
                        ┌─────────┬──────────┼───────────┐
                     feature    test      review      devops
                     agent      agent     agent       agent
                        |         |          |           |
                      writes    writes   reviews +    deploys
                      code      tests    screenshots   to AWS
                        └─────────┴──────────┴───────────┘
                                              |
                              Results + screenshots
                                              |
                                          Telegram → You
```

At any point, if an agent wants to write a file, commit, push, or deploy, it pauses and sends you an approval request:

```
APPROVAL NEEDED
Agent:   feature
Action:  write_file
Detail:  {"path": "src/auth/login.py", "content": "..."}

Reply:   APPROVE A1B2C3D4
      or DENY    A1B2C3D4
```

You reply `APPROVE A1B2C3D4` or `DENY A1B2C3D4` and the agent proceeds or aborts accordingly. Approval requests time out after 30 minutes.

## What it can do (Phase 1)

- Receive natural-language tasks from Telegram
- Decompose tasks into feature → test → review sub-tasks
- Write code (feature agent)
- Write pytest tests (test agent)
- Review code diffs and take screenshots (review agent)
- Send screenshots back to your Telegram
- Run shell commands (read-only in Phase 1)
- Search and read files
- **Work on any external repository** — prefix your message with a target path or URL and agents operate in an isolated git worktree of that project, leaving the harness untouched (see [Architecture — workspace isolation](architecture.md#workspace-isolation))

## What it will do (Phase 2+)

- Commit and push code (with approval)
- Trigger GitHub Actions CI pipelines
- Run CDK diff and deploy to AWS staging (with approval)
- Schedule recurring tasks
- Maintain memory across sessions

## What it deliberately does not do

- Execute production deploys without an explicit approval chain
- Run arbitrary shell commands in Phase 1 (only allowlisted read-only commands)
- Access secrets, credentials, or `.env` files from agent context
- Retain context between unrelated Telegram sessions (each task starts fresh)
