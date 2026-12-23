# Team of Agents (TOA) — Closed-Loop Protocol Specification

Version: `1.0`  
Platform Scope: Platform-agnostic core specification

## 1. Architecture Overview

TOA replaces open peer-to-peer agent swarms ($O(n^2)$ chatter) with a **closed-loop hub-and-spoke pipeline** consisting of **five distinct roles**:

1. **Decider** (Admission Controller & Final Gatekeeper)
2. **Planner** (Decomposition Engine)
3. **Coordinator** (Flow & Bottleneck Controller / "Drum")
4. **Workers** (Scoped Execution Units)
5. **Verifier** (Terminal QA Gatekeeper)

Every handoff uses the canonical JSON message envelope ([`envelope.schema.json`](./schemas/envelope.schema.json)) and passes large outputs by reference (`blob://...`) rather than inline dumps.

## 2. Operations-Research Optimization Rules

Default thresholds live in [`defaults.json`](./defaults.json) and can be overridden per run.

### 2.1 Queuing Control (Little's Law & Kingman's Formula)
- **Little's Law**: track active Work-In-Progress with `L = λW` (active subtasks = arrival rate × average cycle time).
- **Utilization Factor (baseline)**: `U = ρ / (1 - ρ)`, where `ρ` is utilization (`0 <= ρ < 1`).
- **Full Kingman G/G/1 Wait-Time Approximation**:
  $$E[W_q] \approx \frac{c_a^2 + c_s^2}{2} \cdot \frac{\rho}{1 - \rho} \cdot \tau$$
  where:
  - `c_a` = coefficient of variation of inter-arrival times
  - `c_s` = coefficient of variation of service times
  - `ρ` = utilization ratio
  - `τ` = mean service time (`ms`)
- **Two-Lane Adaptive WIP (Don't throttle independent specialists!)**:
  - **Independent Lane** (`lane: "independent"`, auto-selected when a task has no `depends_on` and no `shared_resources`): scales wide up to `independent_wip_max` (default `12`) specialized workers in parallel with zero premature `ρ` throttling.
  - **Shared / Drum Lane** (`lane: "shared"`, auto-selected when a task has `depends_on` or `shared_resources`): enforces `shared_wip_max` (default `3`), `ρ < rho_max` (default `0.80`), and resource-collision locks held across `in_progress`, `awaiting_verification`, and pending `REVISE` rework until Verifier emits `PASS` (or terminal `ESCALATE`/`failed`).
  - **QA Buffer Backpressure**: pauses new dispatches only when `awaiting_verification >= qa_buffer_max` (default `6`), protecting the Verifier Drum from pile-ups.
- Defer or reject low-value subtasks if variance spikes or orchestrator token overhead (`decider + planner + coordinator`) exceeds `overhead_max_ratio` (default `15%`) of the total budget.

### 2.2 Theory of Constraints (Drum-Buffer-Rope)
- **Drum**: Coordinator synthesis + Verifier QA capacity paces the shared lane and QA buffer.
- **Buffer**: Verified outputs are persisted in the run's verified output buffer so downstream Workers never stall on upstream retries.
- **Rope**: Pull new work when its lane slot opens, its `shared_resources` are unlocked, `awaiting_verification < qa_buffer_max`, all dependencies are verified, and the target agent's circuit breaker is closed (or ready for half-open probe).

### 2.3 Shared Budget Ledger (Global vs. Local Optimality)
- All five roles draw from **one shared token budget** and **one global deadline**.
- A safety reserve (`qa_reserve = ceil(total_budget * qa_reserve_ratio)`, default `15%`) is locked exclusively for **Verifier** and **Decider** so execution roles can never starve terminal QA and final sign-off.
- Hard cap: no dispatch is admitted if remaining usable budget is below the estimated cost.

## 3. Caching (Tier 1 & Partial Subtask Reuse)

### 3.1 Tier 1 Exact Cache (with File-Change Fingerprinting)
- Cache keys are computed from **exact canonical JSON** (`sort_keys=True`, compact separators) of normalized `{ goal, constraints, input_refs }`:
  - `goal`: trimmed, internal whitespace collapsed, case-folded.
  - `constraints`: trimmed, deduplicated, sorted.
  - `input_refs`: trimmed, deduplicated, sorted.
- Key = SHA-256 hex digest of the canonical JSON string.
- Referenced local files (and `blob://` artifacts) are hashed into `input_fingerprints`; if any underlying file is modified or removed, the cache entry automatically invalidates and misses. Symbolic references remain unchanged.
- Optional TTL expiry (`cache_ttl_ms`, default 24 hours). An unexpired, fingerprint-matching hit returns the cached output with **0 LLM calls**.

### 3.2 Partial Subtask Cache (`SubtaskCache`)
- Clean (`PASS`, secret-scan clean) subtask outputs are stored individually under `<state_root>/subtask_cache/`.
- During `plan`, tasks are evaluated in topological order using canonical SHA-256 keys of `{ description, constraints, input_refs, evidence_refs, input_fingerprints, dep_hashes }`.
- Unchanged subtasks with verified upstream hashes are copied directly into the new run's verified buffer (`0` worker dispatches, `0` verifier calls, `0` tokens) and tallied under `cached_tasks` and `cache_tokens_saved`.
- Modifying an upstream task or referenced file changes its hash, automatically invalidating only the affected subtask and its downstream dependents. Pass `--no-subtask-cache` to bypass on `plan` or `verify`.

## 4. Canonical Message Envelope (`1.0`)

Schema: [`schemas/envelope.schema.json`](./schemas/envelope.schema.json)

```json
{
  "protocol_version": "1.0",
  "message_id": "msg_001",
  "correlation_id": "run_abc123",
  "causation_id": "msg_000",
  "sender": "coordinator",
  "recipient": "verifier",
  "type": "command",
  "timestamp": "2026-12-23T12:00:00Z",
  "ttl_ms": 30000,
  "idempotency_key": "task_1_attempt_1",
  "expected_version": 1,
  "payload": {
    "task_id": "task_1",
    "constraints": ["must cite sources", "under 300 words"],
    "candidate_output_ref": "blob://outputs/task_1_v1",
    "evidence_refs": ["ref_01", "ref_02"]
  }
}
```

### Artifact URI Scheme (`blob://`)
- All large artifacts are stored via path-safe `blob://<relative_path>` URIs mapped inside `<run_dir>/artifacts/`.
- Traversal segments (`..`), absolute paths, backslashes, and null bytes are rejected.
- Integrity is tracked via SHA-256 checksums in `artifacts_index.json`.

### Optimistic Concurrency (`expected_version`)
- State mutations verify `expected_version == current_version` before committing.
- Mismatches fail cleanly with structured error code `CONFLICT`.

## 5. Verifier Output & Four-Gate Validation

Schema: [`schemas/verifier.schema.json`](./schemas/verifier.schema.json)

Compact handoff sent from Coordinator to Verifier:
`{ "task_id": "...", "constraints": [], "candidate_output_ref": "blob://...", "evidence_refs": [] }`

Four gates:
1. **Requirement Coverage**: binary pass/fail per constraint.
2. **Grounding & Evidence Audit**: claims, numbers, dates, and links trace to verified `evidence_refs`.
3. **Quality & Safety**: clarity, language match, and sensitive-data hygiene (automated secret-scan helper detects API keys, bearer tokens, private keys, and inline secret assignments).
4. **Token Efficiency**: concise, no bloat, no redundant context dumps.

Verdicts:
- `PASS`: store verified output in the Coordinator's buffer.
- `REVISE`: return targeted `patch_directives`; re-run **only** the failing Worker (max `max_revisions = 2`).
- `ESCALATE`: route unresolved conflict or exhausted revision budget to the Decider.

## 6. Lifecycle Events, Error Frames & Fault Tolerance

- Append-only event log ([`schemas/event.schema.json`](./schemas/event.schema.json)) records:
  `task.created`, `task.assigned`, `task.started`, `task.progress`, `task.completed`, `task.failed`, `agent.heartbeat`.
- Structured error frame ([`schemas/error_frame.schema.json`](./schemas/error_frame.schema.json)):
  codes `TIMEOUT`, `RATE_LIMITED`, `SCHEMA_INVALID`, `TOOL_FAILURE`, `PERMISSION_DENIED`, `CONFLICT`.
- **Retries**: transient, retryable faults retry with exponential backoff + jitter up to `max_retries` (default `2`).
- **Circuit Breaker**: trips per agent after `circuit_breaker_threshold` (default `3`) consecutive faults; remains open for `circuit_breaker_cooldown_ms` (default `30000` ms) before allowing a single half-open probe.
- **Dead-Letter Queue (DLQ)**: unrecoverable or max-retry-exhausted messages are appended to `dlq.jsonl` with their full `causation_id` message trace.

## 7. End-to-End Execution Flow

1. User submits Goal → **Decider** checks Tier 1 cache.
2. If miss → **Decider** checks WIP cap (`L = λW`) and budget, routing to **Coordinator** (Tier 2 simple: small 1–4 task runs skip Planner) or **Planner** (Tier 3 complex: 5+ tasks or high coupling).
3. **Planner** (Tier 3 only) outputs a validated dependency DAG and shared token budget → sends to **Coordinator**.
4. **Coordinator** pulls ready subtasks and dispatches to scoped **Workers** (Adaptive Two-Lane DBR).
5. **Worker** completes subtask, stores output via `blob://...`, and submits reference + token usage (`submit-worker`).
6. **Coordinator** sends compact handoff to **one reused Verifier session** (batching ready outputs per wave where possible).
7. **Verifier** runs Four-Gate Validation:
   - `PASS` → store in verified buffer; once all subtasks pass, **Decider** finalizes delivery and updates Tier 1 cache.
   - `REVISE` → re-run **only** the failing Worker with `patch_directives` (up to `max_revisions`).
   - `ESCALATE` → **Decider** resolves conflict, replans, or reports failure clearly with DLQ trace.

> **Token-Diet CLI Rule**: Full canonical envelopes are always persisted on disk (`messages.jsonl`, `events.jsonl`) for auditability, while operational CLI stdout emits minimal single-line JSON by default (`--verbose` restores full pretty-printed telemetry; `status` shows full OR/budget diagnostics).
