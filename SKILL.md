---
name: team-of-agents
description: >-
  Run reliable, token-efficient multi-agent workflows using the closed-loop
  Team of Agents (TOA) framework. Works immediately in ANY AI chat with zero
  setup, no Python required, and optional CLI/subagent bindings for persistent
  budgets, caching, secret scanning, and HTML reports.
---

# Team of Agents (TOA)

A closed-loop, hub-and-spoke multi-agent framework built for **high reliability,
lower token burn, and surgical error recovery**.

Instead of letting AI agents chatter freely in circles (re-reading huge shared
transcripts), TOA routes every request through **five clear roles**:
**Decider**, **Planner**, **Coordinator**, **Workers**, and **Verifier**.

---

## Instant Chat-Only Mode (Zero Setup — Works Anywhere)

Use this mode **by default** in Claude, ChatGPT, Cursor, Codex, Antigravity, or
Agensi when no local CLI is needed. **No installs, no API keys, no scripts.**

### 1. Decider — Smart Routing (Don't Over-Engineer!)
Pick the lightest path that still keeps quality high:
- **Repeat request (inputs unchanged):** Reuse the already-verified answer immediately (**0 extra work**).
- **Simple 1-step task** (quick Q&A, single short edit): Just answer directly! Don't spawn a team.
- **Small multi-step task (2–4 steps):** **Skip the Planner.** Move straight to scoped execution + 4-gate check.
- **Complex or high-stakes task (5+ steps, shared files, financial/legal facts):** Run the full 5-role loop below.

### 2. Planner — Low-Coupling Task Map *(Complex tasks only)*
Break the goal into the smallest clean list of verifiable steps:
- Give each step: **1 clear goal**, **its own constraints**, **only the file(s)/facts it needs**, and **any dependency** (`depends_on`).
- Avoid splitting tiny work just to look parallel — coordination overhead should stay under **15%**.

### 3. Coordinator + Scoped Workers — Execute Cleanly
- Send each step **only** its assigned brief, constraints, and exact source excerpts (never dump the entire conversation history).
- Pass finished upstream outputs forward directly — do not make downstream steps guess.
- If a file/resource is shared, finish and verify one step on it before starting the next edit.

### 4. Verifier — Four-Gate QA Check *(Before delivering!)*
Run **one** disciplined quality check using **exact verbatim source excerpts** (never paraphrased summaries, which trigger false-alarm rework):

1. **Requirement Coverage:** Binary pass/fail per constraint.
2. **Grounding & Evidence:** Every number, date, name, and claim traces to provided sources.
3. **Quality & Safety:** Clear, matches requested language/length, and **zero leaked secrets** (API keys, passwords, tokens, private URLs).
4. **Token Efficiency:** Concise, no filler, no unrequested dumps.

Emit a short verdict:
- **`PASS`:** Deliver the verified output (brief confirmation only).
- **`REVISE`:** List **exact targeted fixes only** (`patch_directives`), re-run **only** the failing step (max 2 retries), never restart already-passed steps.
- **`ESCALATE`:** Stop cleanly and clearly explain the unresolved conflict, missing input, or safety blocker.

---

## Copy-Paste Templates & Deep References

Load only what the current task needs:
- Ready-to-use everyday prompts (no tech jargon): [`references/prompts.md`](./references/prompts.md)
- Detailed role boundaries & system prompts: [`references/roles.md`](./references/roles.md)
- Full OR queuing math, envelopes & fault tolerance: [`references/protocol.md`](./references/protocol.md)
- Overridable defaults & model pricing: [`references/defaults.json`](./references/defaults.json)
- JSON Schemas (Draft 2020-12): [`references/schemas/`](./references/schemas/)
- 3 ready-made workflow examples: [`examples/`](./examples/)

---

## When to Use TOA vs. Open-Board Swarms (e.g., `/swarm`)

| Need | Best Fit |
| --- | --- |
| Quick 1-step answer | **1 single AI** (don't use a team!) |
| Multi-step work with lower token burn & scoped briefs | **TOA** |
| Mandatory 4-gate QA & secret-leak blocking | **TOA** |
| Repeat / partially unchanged workflows (0 AI work on repeats) | **TOA** |
| Surgical rework on only the failing step | **TOA** |
| Open brainstorming across up to 20 agents on one board | **Open swarm (`/swarm`)** |
| Simultaneous code edits on isolated git branch clones | **Open swarm (`/swarm`)** |
| Live mid-run model switching on quota exhaustion | **Open swarm (`/swarm`)** |

---

## Optional: Native Subagent Bindings (Antigravity)

When your host supports subagents (`define_subagent` / `invoke_subagent`, keep `workspace: "inherit"`):

| TOA Role | Binding | Scope |
| --- | --- | --- |
| **Decider** | Primary agent | Routes & signs off; no domain editing |
| **Planner** | `toa-planner` (`enable_write_tools=false`) | Tier 3 only; outputs `plan.schema.json` |
| **Coordinator** | Primary agent | Dispatches briefs, enforces WIP & surgical rework |
| **Worker** | `toa-worker-<task>` (write tools only if needed) | Single subtask + minimal allowed inputs |
| **Verifier** | **1 reused** `toa-verifier` (`enable_write_tools=false`) | Reuse via `send_message`; batch ready wave outputs |

---

## Optional: Local Python CLI Engine (`scripts/toa.py`)

Only needed when you want **persistent disk state, SHA-256 caching, automatic
secret redaction, USD cost tracking, or offline HTML reports**. Pure Python 3.10+
stdlib — zero `pip install`.

### One-Command Run (Fastest)
```bash
# Built-in offline mock (no API key needed)
python3 scripts/toa.py run --provider mock \
  --goal "Summarize Q4 launch memo" \
  --input-files examples/research-and-cite/source_q4.txt \
  --report report.html

# Resume an interrupted run without re-paying for verified steps
python3 scripts/toa.py resume --run-id <run_id>

# Auto-redact secrets from a file before passing it to any agent
python3 scripts/toa.py redact --file notes.txt --out clean_notes.txt
```
Supports `--provider mock | gemini | openai | anthropic` (reads `GEMINI_API_KEY`,
`OPENAI_API_KEY`, or `ANTHROPIC_API_KEY` from your environment).

### Step-by-Step Control Mode
Global flags: `--state-dir <path>` (default `.toa`), `--quiet` (drops echoed
descriptions/constraints; always keeps errors, secret `findings`, and
`patch_directives`), `--verbose` (full pretty-printed telemetry).

```bash
# 1. Start run & check Tier 1 cache / auto-tier route (1–4 tasks skip Planner)
python3 scripts/toa.py init --goal "..." --constraints "cite sources" --budget 20000
python3 scripts/toa.py route --run-id <id> --complexity auto --tasks 3

# 2. Register plan (reuses unchanged verified subtasks unless --no-subtask-cache)
python3 scripts/toa.py plan --run-id <id> --file path/to/plan.json

# 3. Pull ready task (two-lane WIP: independent=12, shared=3, lock-until-PASS)
python3 scripts/toa.py dispatch --run-id <id>

# 4. Store artifact + complete worker + scan secrets in one shot
python3 scripts/toa.py submit-worker --run-id <id> --task-id <t> --uri blob://outputs/<t>.md --file out.md

# 5. Record Verifier verdict (PASS / REVISE / ESCALATE)
python3 scripts/toa.py verify --run-id <id> --task-id <t> --file verdict.json

# 6. Finalize (refuses unless ALL tasks PASS) & render offline HTML report
python3 scripts/toa.py finalize --run-id <id>
python3 scripts/toa.py report --run-id <id> --out report.html
```

*(Other helpers: `fail`, `status`, `dlq`, `heartbeat`, `validate`, `scan-secrets`, `cache-get`, `artifact-put`, `artifact-get`.)*
