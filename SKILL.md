---
name: team-of-agents
description: >-
  Orchestrate reliable, budget-bounded multi-agent workflows using the
  Operations-Research Optimized Closed-Loop Team of Agents (TOA) framework.
  Use when a task benefits from structured decomposition, strict WIP limits,
  shared token budgets, surgical rework, and four-gate QA verification across
  Decider, Planner, Coordinator, Worker, and Verifier roles.
---

# Team of Agents (TOA)

A closed-loop, hub-and-spoke multi-agent framework with **five distinct roles**
(**Decider**, **Planner**, **Coordinator**, **Workers**, **Verifier**),
operations-research admission control (Little's Law, Kingman's G/G/1 formula,
Drum-Buffer-Rope, shared budget ledger), canonical JSON envelopes, and a
zero-dependency Python 3 stdlib CLI.

## Progressive Disclosure References

Read only what the current step needs:
- Protocol, OR math, envelopes & fault tolerance: [`references/protocol.md`](./references/protocol.md)
- Role boundaries & system prompt contracts: [`references/roles.md`](./references/roles.md)
- Overridable default policy thresholds: [`references/defaults.json`](./references/defaults.json)
- JSON Schemas (Draft 2020-12): [`references/schemas/`](./references/schemas/)
- Deterministic CLI engine: [`scripts/toa.py`](./scripts/toa.py)
- Ready-made starter templates: [`examples/`](./examples/)

## Quick Antigravity Subagent Bindings

Bind TOA roles to native Antigravity subagents using `define_subagent` /
`invoke_subagent` (keep `workspace: "inherit"`), `send_message`, and
`manage_subagents`:

| TOA Role | Antigravity Binding | Tool Scope |
| --- | --- | --- |
| **Decider** | Primary agent (or dedicated `toa-decider` subagent) | `run_command` (for `toa.py`), no domain editing |
| **Planner** | `define_subagent(name="toa-planner", enable_write_tools=false)` | Read/research only; outputs `plan.schema.json` |
| **Coordinator** | Primary agent running `scripts/toa.py` | Orchestrates state, WIP gate, buffer, retries & DLQ |
| **Worker** | Scoped `define_subagent(name="toa-worker-<task>", enable_write_tools=<needed>)` | Minimal subtask inputs + allowed tools only |
| **Verifier** | **1 reused** `define_subagent(name="toa-verifier", enable_write_tools=false)` | Read-only QA; reuse its `conversationId` via `send_message` across the whole run |

For non-Antigravity hosts, ignore the table above and follow
[`references/protocol.md`](./references/protocol.md) directly with any agent runner.

## Closed-Loop Execution Runbook

Always run commands relative to the skill directory (or pass the path to
`scripts/toa.py`). All CLI commands emit **compact single-line token-diet JSON**
by default so orchestration bookkeeping stays tiny; pass `--quiet` to drop
echoed descriptions/constraints (preserving errors, secret `findings`, and
`patch_directives`), or `--verbose` when you need full pretty-printed telemetry.

> **Fastest standalone run:** `python3 scripts/toa.py run --provider mock|gemini|openai|anthropic --goal "..." --input-files ... --report report.html` runs parallel scoped Workers with verified upstream handoffs, exact provider tokens, USD cost tracking, retries/DLQ, caching, and optional HTML report. *(Resume an interrupted run without re-paying verified work via `toa.py resume --run-id <id>`, or mask secrets via `redact --file <path>`.)*

### 1. Initialize Run (Decider)
```bash
python3 scripts/toa.py init \
  --goal "Summarize quarterly metrics with citations" \
  --constraints "cite sources" "under 300 words" \
  --budget 20000 \
  --deadline-ms 300000
```
Record the returned `run_id`.

### 2. Tier 1 Cache Check & Admission Routing (Decider)
```bash
python3 scripts/toa.py route --run-id <correlation_id> --complexity auto --tasks <est_subtasks>
```
- If `tier == "TIER_1_CACHE"`: return `result` immediately (**0 LLM calls**).
- If `tier == "TIER_2_SIMPLE"` (**auto-selected for small 1–4 task runs**): **skip `toa-planner`**, write the lean plan directly as Coordinator, and go straight to dispatch.
- If `tier == "TIER_3_COMPLEX"` (5+ tasks, high budget, or complex dependencies): invoke `toa-planner` with only the goal, constraints, budget, and deadline to produce a DAG conforming to [`plan.schema.json`](./references/schemas/plan.schema.json).

### 3. Register Plan (Coordinator)
```bash
python3 scripts/toa.py plan --run-id <correlation_id> --file path/to/plan.json
```
This validates the schema, checks for cycles, verifies budget headroom against
the reserved QA tokens (`qa_reserve_ratio`), automatically reuses unchanged
verified subtasks from `subtask_cache/` (pass `--no-subtask-cache` to bypass),
and appends `task.created` events.

### 4. Pull-Based Dispatch Loop (Coordinator — Adaptive Two-Lane DBR)
TOA uses **Two-Lane Adaptive WIP** so independent specialists are never needlessly bottlenecked:
- **Independent lane** (`lane: "independent"` or auto-selected when a task has no `depends_on` and no `shared_resources`): scales wide up to `independent_wip_max` (default `12`) specialized workers in parallel.
- **Shared / Drum lane** (`lane: "shared"` or tasks with `depends_on` / `shared_resources`): stays tightly capped at `shared_wip_max` (default `3`, `rho_max: 0.80`) with collision locks held **until Verifier emits `PASS`** (including through `awaiting_verification` and any `REVISE` rework) so two workers never collide or overwrite unverified changes.
- **QA buffer backpressure**: pauses new dispatches only when `awaiting_verification` reaches `qa_buffer_max` (default `6`).

```bash
python3 scripts/toa.py dispatch --run-id <correlation_id>
```
Invoke a scoped `toa-worker` subagent with **only** the returned `brief`.

### 5. Submit Artifact, Complete Worker & Secret Scan (Single Shot)
Use `submit-worker` to store the `blob://` artifact, record token usage, run
the automated sensitive-data scan, and emit the compact `handoff` in **one**
command:
```bash
python3 scripts/toa.py submit-worker \
  --run-id <correlation_id> \
  --task-id <task_id> \
  --uri "blob://outputs/<task_id>_v1.md" \
  --file path/to/worker_output.md
```
*(Omit `--tokens` to auto-estimate from text length `ceil(chars/4)`, or pass
`--tokens <actual>` to record an exact count. Individual `artifact-put`,
`complete-worker`, and `scan-secrets` commands remain available.)*

### 6. Run Verifier (Four-Gate QA — Reuse 1 Instance!)
- Spawn **`toa-verifier` once per run** via `invoke_subagent` and save its
  `conversationId`.
- For later waves, revisions, or follow-up tasks, **reuse that same verifier**
  with `send_message` (and batch ready artifacts from the same wave together)
  instead of spinning up new subagents.
- Send only the compact `handoff` + `clean` / `findings` summary from
  `submit-worker` (if including source context inline, use **exact verbatim
  excerpts** or `evidence_refs`—never paraphrased summaries, which can trigger
  false-alarm `REVISE` loops), then submit its JSON verdict (`verifier.schema.json`):
```bash
python3 scripts/toa.py verify \
  --run-id <correlation_id> \
  --task-id <task_id> \
  --file path/to/verdict.json
```
*(Omit `--tokens` to auto-estimate, or pass `--tokens <actual>`; clean `PASS`
outputs are cached for partial subtask reuse unless `--no-subtask-cache` is set.)*
- **`PASS`**: stored in verified output buffer and releases any `shared_resources` lock. Continue pulling downstream tasks.
- **`REVISE`**: re-dispatch **only** that failing task with its `patch_directives` (up to `max_revisions`); its `shared_resources` lock stays held with rework priority. Never restart already-passed tasks.
- **`ESCALATE`**: halt affected task, release its lock, and route to Decider for replanning, user clarification, or clean failure report.

### 7. Handle Errors, Retries, Circuit Breakers & DLQ
If a Worker or tool fails, submit a structured error frame (`error_frame.schema.json`):
```bash
python3 scripts/toa.py fail \
  --run-id <correlation_id> \
  --task-id <task_id> \
  --agent <agent_id> \
  --file path/to/error_frame.json
```
The CLI applies exponential backoff + jitter, updates the agent's circuit
breaker, and sends unrecoverable or max-retry-exhausted messages to `dlq.jsonl`
with the full causation trace.

### 8. Finalize Delivery (Decider)
```bash
python3 scripts/toa.py finalize --run-id <correlation_id>
```
Refuses sign-off unless **all** tasks are `PASS` in the verified buffer. When
accepted, writes the delivery summary and stores the result in Tier 1 cache
(with SHA-256 content fingerprints of referenced local files so changes
automatically invalidate stale hits).

## When to Use TOA vs. `/swarm`

| Need | Best Fit | Why |
| --- | --- | --- |
| Strict token budget & protected QA reserve | **TOA** | Enforces one hard cap + 15% QA reserve across all roles |
| Guaranteed 4-gate QA & secret-leak blocking | **TOA** | Verifier + redacting scanner run before delivery |
| Repeat requests at zero AI cost | **TOA** | Tier 1 exact cache (with file-change invalidation) + partial subtask reuse |
| Surgical rework on failures & error recovery | **TOA** | Re-runs only failing subtask; circuit breaker + DLQ traces |
| Parallel specialized subtasks (no shared edits) | **TOA** | Independent lane runs up to 12 specialists in parallel with compact handoffs |
| Up to 20 agents openly collaborating on a board | **`/swarm`** | Shared public message board with `@mention` briefs & helper spawning |
| Simultaneous code edits on isolated git branches | **`/swarm`** | Built-in `share` / `branch` workspace clones |
| Live mid-run model switching on quota exhaustion | **`/swarm`** | Preserves worker history while switching models on the fly |

## Verification & Diagnostics

- Generate an offline, self-contained HTML run summary dashboard:
  ```bash
  python3 scripts/toa.py report --run-id <correlation_id> --out report.html
  ```
- Inspect run health, OR metrics (`L = λW`, `ρ`, `ρ/(1-ρ)`, Kingman `E[Wq]`),
  per-lane WIP (`independent`, `shared`, `qa_buffer`), budget ledger,
  `spend_sources` (`exact` vs `estimated`), cache savings, overhead %,
  QA reserve, circuit breakers, and DLQ (add global `--verbose` before the
  subcommand for pretty-printed JSON on any command):
  ```bash
  python3 scripts/toa.py --verbose status --run-id <correlation_id>
  ```
- Validate any JSON artifact against a TOA schema:
  ```bash
  python3 scripts/toa.py validate --schema envelope --file msg.json
  ```
- Run the test suite:
  ```bash
  python3 -m unittest discover -s tests -v
  ```
