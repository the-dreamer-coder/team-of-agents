---
name: team-of-agents
description: >-
  Run reliable, token-efficient multi-agent workflows using the closed-loop
  Team of Agents (TOA) framework. Zero setup — works in any AI chat, with
  optional subagent and Python CLI bindings for caching, budgets, and reports.
---

# Team of Agents (TOA)

A closed-loop, hub-and-spoke workflow with **five roles** (**Decider**,
**Planner**, **Coordinator**, **Workers**, **Verifier**) designed to cut
group-chat token waste, catch errors before delivery, and fix **only** failing
steps.

---

## Instant Chat Mode (Default — Zero Setup)

Use this directly in Claude, ChatGPT, Cursor, Codex, Antigravity, or Agensi.

### 1. Decider — Pick the Lightest Path
- **Repeat request (unchanged inputs):** Reuse the verified answer (**0 extra work**).
- **1-step task:** Answer directly. Don't spin up a team.
- **2–4 steps:** **Skip Planner** → execute scoped steps → run 4-gate check.
- **5+ steps or high-stakes:** Run the full 5-role loop below.

### 2. Planner *(Complex tasks only)*
Break the goal into the smallest clean list of verifiable steps. Each step gets:
**1 clear goal**, **constraints**, **only the file(s)/facts it needs**, and
**dependencies** (`depends_on`). Keep coordination overhead under **15%**.

### 3. Coordinator + Scoped Workers
- Pass each step **only** its brief, constraints, and exact source facts (never dump full chat history).
- Forward verified upstream outputs directly so later steps never guess.
- Run tasks touching the same file/resource one at a time until verified.

### 4. Verifier — Four-Gate QA *(Before delivering!)*
Check against **exact verbatim excerpts** (never paraphrased summaries, which
cause false-alarm rework):
1. **Coverage:** Binary pass/fail per constraint.
2. **Grounding:** Every number, date, name, and claim traces to real sources.
3. **Safety & Quality:** Clear, right format/length, **zero leaked secrets**.
4. **Efficiency:** Concise — no filler or unrequested dumps.

Verdict:
- **`PASS`:** Deliver the verified output.
- **`REVISE`:** List **targeted fixes only**, re-run **only** the failing step (max 2 retries).
- **`ESCALATE`:** Stop cleanly and state the unresolved conflict or missing input.

---

## Load Only What You Need

- Everyday starter prompts: [`references/prompts.md`](./references/prompts.md)
- Job-specific QA checklists: [`references/checklists.md`](./references/checklists.md)
- Optional Python CLI (`run`, `resume`, `redact`, `report`, caching): [`references/cli.md`](./references/cli.md)
- Detailed role contracts: [`references/roles.md`](./references/roles.md)
- OR math, envelopes & fault tolerance: [`references/protocol.md`](./references/protocol.md)
- Policy defaults & pricing: [`references/defaults.json`](./references/defaults.json)
- Workflow examples: [`examples/`](./examples/)

## When to Use TOA vs. `/swarm`

- **1-step task** → **1 single AI** (don't use a team).
- **Multi-step, budget-bounded, repeat/cached, or strict QA** → **TOA**.
- **Open brainstorming (up to 20 agents), git-branch clones, or live model switching** → **`/swarm`**.

## Optional Antigravity Subagent Bindings

Keep `workspace: "inherit"`:
- **Decider / Coordinator:** Primary agent
- **Planner (Tier 3 only):** `toa-planner` (`enable_write_tools=false`)
- **Worker:** `toa-worker-<task>` (write tools only if needed)
- **Verifier:** **1 reused** `toa-verifier` (`enable_write_tools=false`, reuse via `send_message`)
