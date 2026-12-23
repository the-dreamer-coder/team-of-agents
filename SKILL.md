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
| **Verifier** | `define_subagent(name="toa-verifier", enable_write_tools=false)` | Read-only QA; outputs `verifier.schema.json` |

For non-Antigravity hosts, ignore the table above and follow
[`references/protocol.md`](./references/protocol.md) directly with any agent runner.

## Closed-Loop Execution Runbook

Always run commands relative to the skill directory (or pass the path to
`scripts/toa.py`). All CLI commands emit JSON to stdout.

### 1. Initialize Run (Decider)
```bash
python3 scripts/toa.py init \
  --goal "Summarize quarterly metrics with citations" \
  --constraints "cite sources" "under 300 words" \
  --budget 20000 \
  --deadline-ms 300000
```
Record the returned `correlation_id` and `run_dir`.

### 2. Tier 1 Cache Check & Admission Routing (Decider)
```bash
python3 scripts/toa.py route --run-id <correlation_id> --complexity auto
```
- If `tier == "TIER_1_CACHE"`: return `cached_output_ref` immediately (**0 LLM calls**).
- If `tier == "TIER_2_SIMPLE"`: register a 1-task plan and skip straight to Coordinator dispatch.
- If `tier == "TIER_3_COMPLEX"`: invoke `toa-planner` with only the goal, constraints, budget, and deadline to produce a DAG conforming to [`plan.schema.json`](./references/schemas/plan.schema.json).

### 3. Register Plan (Coordinator)
```bash
python3 scripts/toa.py plan --run-id <correlation_id> --file path/to/plan.json
```
This validates the schema, checks for cycles, verifies budget headroom against
the reserved QA tokens (`qa_reserve_ratio`), and appends `task.created` events.

### 4. Pull-Based Dispatch Loop (Coordinator — Drum-Buffer-Rope)
Check status and pull ready tasks strictly one slot at a time (`active_wip < wip_max`
and `ρ < rho_max`):
```bash
python3 scripts/toa.py dispatch --run-id <correlation_id>
```
Invoke a scoped `toa-worker` subagent with **only** the returned
`worker_brief` (`task_id`, `description`, `constraints`, `input_refs`,
`evidence_refs`, optional `patch_directives`, and `allowed_tools`).

### 5. Save Artifact & Complete Worker
```bash
python3 scripts/toa.py artifact-put \
  --run-id <correlation_id> \
  --uri "blob://outputs/<task_id>_v1.md" \
  --file path/to/worker_output.md

python3 scripts/toa.py complete-worker \
  --run-id <correlation_id> \
  --task-id <task_id> \
  --artifact-uri "blob://outputs/<task_id>_v1.md" \
  --tokens <actual_tokens_used>
```
This returns the compact `verifier_handoff` payload (no full context dump).

### 6. Run Secret Hygiene Scan & Verifier (Four-Gate QA)
Run the automated sensitive-data check first:
```bash
python3 scripts/toa.py scan-secrets --run-id <correlation_id> --uri "blob://outputs/<task_id>_v1.md"
```
Invoke `toa-verifier` with the compact `verifier_handoff` + secret-scan summary,
then submit its JSON verdict (`verifier.schema.json`):
```bash
python3 scripts/toa.py verify \
  --run-id <correlation_id> \
  --task-id <task_id> \
  --file path/to/verdict.json \
  --tokens <verifier_tokens_used>
```
- **`PASS`**: stored in verified output buffer. Continue pulling downstream tasks.
- **`REVISE`**: re-dispatch **only** that failing task with its `patch_directives` (up to `max_revisions`). Never restart already-passed tasks.
- **`ESCALATE`**: halt affected task and route to Decider for replanning, user clarification, or clean failure report.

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
accepted, writes the delivery summary and stores the result in Tier 1 cache.

## Verification & Diagnostics

- Inspect run health, OR metrics (`L = λW`, `ρ`, `ρ/(1-ρ)`, Kingman `E[Wq]`),
  budget ledger, overhead %, QA reserve, circuit breakers, and DLQ:
  ```bash
  python3 scripts/toa.py status --run-id <correlation_id>
  ```
- Validate any JSON artifact against a TOA schema:
  ```bash
  python3 scripts/toa.py validate --schema envelope --file msg.json
  ```
- Run the test suite:
  ```bash
  python3 -m unittest discover -s tests -v
  ```
