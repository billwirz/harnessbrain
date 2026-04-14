# ROADMAP

## What this document is

A reference for humans and agents. It captures where this system is going, why, what we
learned from studying production-scale systems (specifically OpenAI's Symphony), and what
needs to be built at each phase to get there.

If you are an agent reading this: treat it as architectural intent, not a task list.
If you are a human reading this: this is the plan.

---

## The vision

The end state is a system where you describe what you want — in plain language, at any
level of ambition — and the system builds it.

```
You:     "Build me a custom voice assistant I can run on a Raspberry Pi,
          smarter than Alexa, with 1.5 million lines of code."

System:  [hours / days / weeks later]
         "Done. Here's the repo, the tests are green, and here's a demo video."
```

You are the product manager. The system is the engineering team.

The path there is an **exponential curve of autonomy**. The system earns trust by
demonstrating correctness. As trust increases, approval gates narrow. As approval gates
narrow, throughput increases. More throughput means more ambitious tasks are feasible.

Control and autonomy are not opposites — they are inverses on the same curve, and the
system climbs that curve by proving itself.

---

## Current state — Phase 1

**What works today:**
- Send a task in Telegram from your phone
- Orchestrator decomposes it via Claude Haiku into a `feature → test → review` pipeline
- Specialist agents execute with isolated contexts and provider fallback chains
- Every destructive action (write, commit, push, deploy) pauses for your `APPROVE <token>` reply
- Screenshots of reviewed output come back to your phone

**Current constraints (by design):**
- Sequential task execution — one agent runs at a time
- All file writes require approval — you are the bottleneck
- `devops` agent disabled
- No persistent memory across Telegram sessions
- No background polling — system only acts when you send a message

**Recently shipped:**
- Workspace isolation — agents can now target any external repository via message prefix (`repo: ~/path/to/project  task description`). Per-session git worktrees keep concurrent or sequential sessions from conflicting.

**Stack:** Python + asyncio, Anthropic / OpenRouter / Gemini / Mistral, Telegram,
Playwright screenshots, AWS CDK (Phase 2+)

---

## What Symphony taught us

[OpenAI Symphony](https://github.com/openai/symphony) is a production-scale coding agent
orchestrator that reportedly processes ~1 billion tokens per day. It is written in Elixir,
polls Linear for issues, and autonomously dispatches Codex agents to complete tasks and
land PRs — with minimal human involvement.

It is the grown-up version of what this system is building toward.

### What Symphony does that we should adopt (in priority order)

**1. Workspace isolation per task** ✅ *Shipped*

Symphony creates a deterministic directory per issue under a configured root, with
lifecycle hooks. Our agents can now target any external repository and get an isolated
git worktree per session under `workspaces/<session_id>/` on a fresh `agent/<session_id>`
branch. Two concurrent sessions cannot corrupt each other's work.

*What was built:* `orchestrator/workspace_manager.py` + `tools/context.py` (WORKSPACE_ROOT contextvar). Message prefix syntax: `repo: ~/path/to/project  task`. Prerequisite for concurrency is now satisfied.

**2. Cancellation tokens in the agentic loop**

Symphony reconciles running agents against the issue tracker on every poll tick. If an
issue is no longer eligible, the agent is stopped. We have no equivalent — if you send
`CANCEL` on Telegram, the agent keeps running.

*What to build:* A `CancellationToken` per session checked at the top of every iteration
in `agent_runner._run_agentic_loop`. The Telegram bridge sets it; the loop checks it.

**3. Filesystem-based checkpoint and crash recovery**

Symphony reconstructs full runtime state from the workspace filesystem on restart — no
database needed. Our `state_store.py` is JSON-in-memory and does not survive a process
crash mid-task.

*What to build:* Write checkpoints to `workspace/<session_id>/checkpoint.json` after
every tool call. On startup, scan workspace directories and offer to resume interrupted
sessions.

**4. Lifecycle hooks around every agent run**

Symphony runs shell scripts at `after_create`, `before_run`, `after_run`,
`before_remove`. These handle: environment setup, dependency installation, branch
checkout, test execution, artifact archival.

*What to build:* A `hooks/` directory with standardised scripts that run before and after
each agent. `before_run.sh` checks out the right branch and installs deps. `after_run.sh`
runs the test suite and posts results back.

**5. Background polling as a complement to Telegram**

Symphony is always-on — it watches Linear and dispatches work continuously. We only act
when you message. This means you have to remember to assign work.

*What to build:* An optional `GitHubPoller` (or Linear poller) that runs alongside the
Telegram bot. New issues in a "To Do" state → auto-dispatch to task planner. Telegram
remains for high-priority and manual work.

### What we have that Symphony doesn't

These are genuine advantages. Do not trade them away.

| Our feature | Why it matters |
|---|---|
| Multi-specialist agents | Feature / test / review / devops separation. Symphony uses a single general agent per issue. |
| Multi-provider fallback | Resilience and cost control. Symphony runs Codex only. |
| Cost-tiered routing | Cheap models for test writing; expensive models only where needed. |
| Phone control from anywhere | No terminal required. |
| Playwright screenshot review | No equivalent in Symphony. |
| AWS CDK deployment story | Symphony has no deployment capability. |
| Per-agent approval granularity | `devops` is gated while `feature` flows freely. |

### Why we will never reach Symphony's raw throughput — and why that's fine

Symphony hits 1B tokens/day because:
- Elixir's BEAM VM runs millions of concurrent lightweight processes
- Codex agents are dispatched N-at-a-time across hundreds of issues simultaneously
- There is **no human in the loop** — the approval gate is the throughput bottleneck

Our system's throughput is bounded by how fast you reply to Telegram messages. That is
not a bug. It is the current design. The approval gate exists because the system has not
yet earned unconditional trust.

As the system matures and the harness improves (see below), approval gates will narrow.
The autonomy curve will rise. Throughput will follow.

---

## What "harness engineering" means here

The harness is everything *around* the coding agent that makes it safe and effective to
run unsupervised. Not the model's intelligence — the scaffolding.

Claude Code is a harness. Symphony is a harness. Our `agent_runner.py` + `approval_gate.py`
+ `tools/` is a harness. The `.claude/settings.json` hooks and `config/agents.yaml` are
harness configuration.

| Harness layer | Current state | Target state |
|---|---|---|
| Execution environment | Agents run in shared project root | Docker container or git worktree per agent run |
| Feedback loops | Agent writes code; human reviews | Tests auto-run after every agent; failures fed back; agent self-corrects |
| Safety boundaries | Approval gates + tool deny lists | Sandboxed filesystem; network isolation for untrusted code |
| Context at scale | Per-agent message history, cleared each session | Semantic code graph; agents understand large codebases without reading everything |
| Recovery | JSON checkpoint, in-memory only | Filesystem checkpoints; restartable mid-task after days |
| Observability | `audit_hook.py` + Telegram updates | Dashboard: running agents, CI status, token spend, work history |

Building a mature harness is what makes it safe to remove approval gates. You do not earn
trust by hoping agents behave — you earn it by making misbehaviour automatically detectable
and recoverable.

---

## Phase roadmap

### Phase 1 — Supervised (current)

Approval on everything. System proves it is correct.

Unlock criteria: test suite consistently green, audit logs show no unexpected tool calls,
all three active agents (feature / test / review) produce acceptable output across 20+
real tasks.

### Phase 2 — Trusted

Low-risk actions auto-approve. High-risk escalate.

Key changes:
- `devops` agent enabled with mandatory dry-run before any deploy
- `git commit` auto-approved for non-main branches after test suite passes
- Workspace isolation (git worktrees) in place
- Cancellation tokens implemented
- GitHub Actions CI integrated into the review agent's feedback loop

Unlock criteria: system runs 48 hours unattended on background tasks without producing
a broken commit.

### Phase 3 — Autonomous

Architect agent plans. You approve the plan, not the code.

Key changes:
- Hierarchical task planner: Epic → Feature → Story → Task (not a flat list)
- Parallel work streams: multiple feature agents on different modules simultaneously
- Inter-agent interface contracts: agents coordinate on shared APIs without human mediation
- Long-running project memory: context persists across days, not just one Telegram session
- Background poller: GitHub Issues → auto-dispatch, no Telegram message required

Unlock criteria: system completes a self-contained feature (e.g. "add OAuth login") from
a single high-level instruction, with no mid-task approvals, producing green tests and a
mergeable PR.

### Phase 4 — Magical fairy land

"Build me X" → finished product.

Key changes:
- Architect agent conducts a design session with you (interactive, not just decomposition)
- Work tree spans weeks; agents hand off between sessions
- Self-healing: agent detects its own regressions and fixes them before surfacing results
- Semantic codebase understanding at 1M+ lines of code
- Proof-of-work artifacts: demo video, architecture diagram, test coverage report — all
  generated automatically

Dependencies beyond code:
- More capable base models (sustained coherence over very long tasks — coming)
- Mature harness with full sandboxing and feedback loops (we build this)
- Trust established through Phases 1–3 (we earn this)

---

## Implementation priority list

Ordered by impact and prerequisite dependency:

1. ~~**Git worktree workspace isolation**~~ ✅ Done — `workspace_manager.py` + `tools/context.py`
2. **Cancellation tokens in the agentic loop** — makes the system interruptible; `CancellationToken` per session, checked at the top of `_run_agentic_loop`
3. **Filesystem-based checkpoints** — crash recovery; write `workspaces/<session_id>/checkpoint.json` after every tool call; scan on startup to offer resume
4. **`before_run` / `after_run` lifecycle hooks** — automates setup/teardown; `hooks/before_run.sh` checks out branch + installs deps; `hooks/after_run.sh` runs tests + posts results
5. **CI feedback into the review agent** — closes the loop; agents see test results, not just diffs
6. **Hierarchical task planner** — replaces flat task list with Epic → Task tree
7. **Background GitHub/Linear poller** — makes the system proactive; requires item 3 first (state must survive process restarts)
8. **Parallel agent dispatch** — requires items 2–3 first
