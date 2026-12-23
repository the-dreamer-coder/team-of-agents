# Team of Agents (TOA)

A lightweight, zero-dependency, **Operations-Research Optimized Closed-Loop Multi-Agent Framework** — packaged as a reusable skill and CLI tool anyone can drop into their AI workflow.

Instead of letting AI agents chatter freely in circles (which burns tokens fast and compounds mistakes), **TOA** uses a disciplined **5-role hub-and-spoke loop**, automatic workload limits, a single shared token budget, surgical rework on only the failing step, and a four-gate quality check before anything reaches the user.

---

## Architecture

```mermaid
flowchart LR
    U[User Goal] --> D[Decider<br/>Cache + Admission + Final Sign-Off]
    D -->|Tier 1: Exact Cache Hit<br/>0 LLM Calls| U
    D -->|Tier 2: Simple| C[Coordinator<br/>Drum-Buffer-Rope]
    D -->|Tier 3: Complex| P[Planner<br/>Acyclic Task Graph]
    P --> C
    C -->|Scoped Brief + WIP Limit| W[Workers<br/>Bounded Subtasks]
    W -->|blob:// Artifact Ref| C
    C -->|Compact Handoff| V[Verifier<br/>4-Gate QA]
    V -->|PASS → Verified Buffer| C
    V -->|REVISE → Patch Directives Only| C
    V -->|ESCALATE / DLQ Trace| D
    C -->|All Tasks Verified| D
    D -->|Final Delivery + Cache| U
```

## Five Specialized Roles

| Role | Job |
| --- | --- |
| **Decider** | Front door and final sign-off. Checks the Tier 1 cache first, routes simple vs. complex tasks, handles escalations, and only approves delivery after every task passes QA. |
| **Planner** | Breaks complex goals into a clean, cycle-free task graph with one shared budget, one global deadline, and minimal coupling. |
| **Coordinator** | The traffic controller ("Drum" & "Rope"). Pulls ready tasks strictly within Work-In-Progress limits, buffers verified outputs, and re-runs *only* failing subtasks on rework. |
| **Workers** | Focused specialists that receive only the inputs, evidence references, and tools allowed for one subtask. |
| **Verifier** | Terminal quality gatekeeper. Runs Four-Gate Validation (**Requirement Coverage**, **Grounding & Evidence**, **Quality & Safety**, **Token Efficiency**) and emits `PASS`, `REVISE` (targeted patch directives), or `ESCALATE`. |

## Built-In Safeguards (Zero External Dependencies)

- **Python 3 standard library only** — no `pip install`, no database, no paid services.
- **Tier 1 Exact Cache**: Canonical JSON + SHA-256 key of normalized `{ goal, constraints, input_refs }` with optional TTL expiry (0 LLM calls on repeat requests).
- **Queuing Control**:
  - Little's Law WIP tracking (`L = λW`).
  - Baseline utilization factor `ρ / (1 − ρ)` **and** full Kingman G/G/1 wait-time estimate `((c_a² + c_s²) / 2) × (ρ / (1 − ρ)) × τ`.
  - Drum-Buffer-Rope pull-based slot gating before `ρ` approaches `1.0`.
- **Shared Budget Ledger**: One hard cap across all five roles, a protected QA reserve (`15%` default for Verifier + Decider), and orchestrator overhead throttling above `15%`.
- **Canonical Envelopes & JSON Schemas**: Draft 2020-12 schemas in [`references/schemas/`](./references/schemas/) validated locally by [`scripts/schemas.py`](./scripts/schemas.py).
- **Path-Safe Artifacts & Secret Scan**: `blob://` references resolve strictly inside each run's `artifacts/` folder with SHA-256 integrity checks, plus an automated regex secret scanner for Verifier Gate (c).
- **Fault Tolerance**: Exponential backoff with jitter, per-agent circuit breaker, optimistic version locking (`expected_version`), append-only lifecycle events (`events.jsonl`), and Dead-Letter Queue (`dlq.jsonl`) with full causation traces.

## Quickstart

Requirements: Python 3.10+ (nothing else to install).

```bash
# 1. Run the automated test suite
python3 -m unittest discover -s tests -v

# 2. Start a new run
python3 scripts/toa.py init \
  --goal "Summarize quarterly metrics with citations" \
  --constraints "cite sources" "under 300 words" \
  --budget 20000

# 3. Route (Tier 1 cache check -> Tier 2 simple or Tier 3 complex)
python3 scripts/toa.py route --run-id <correlation_id>

# 4. Inspect live OR metrics, budget ledger, verified buffer & DLQ
python3 scripts/toa.py status --run-id <correlation_id>

# 5. Validate any JSON payload against TOA schemas
python3 scripts/toa.py validate --schema envelope --file path/to/msg.json

# 6. Scan text or a blob:// artifact for leaked secrets
python3 scripts/toa.py scan-secrets --file path/to/output.md
```

## CLI Commands

| Command | Purpose |
| --- | --- |
| `init` | Create a new run with goal, constraints, budget, deadline, and optional policy overrides |
| `route` | Decider Tier 1 cache check and Tier 2 / Tier 3 admission routing |
| `plan` | Validate and register a Planner DAG (`plan.schema.json`, cycle check, QA reserve check) |
| `dispatch` | Coordinator DBR pull-gate: assign the next ready subtask to a scoped Worker |
| `artifact-put` / `artifact-get` | Store or read path-safe `blob://` artifacts with SHA-256 integrity verification |
| `complete-worker` | Record Worker output & spend and emit compact Verifier handoff |
| `verify` | Validate Verifier verdict, run secret scan, buffer `PASS`, trigger surgical `REVISE`, or `ESCALATE` |
| `fail` | Record structured error frame, update circuit breaker, compute backoff, or route to DLQ |
| `finalize` | Decider sign-off (only when all tasks are `PASS`) and write Tier 1 cache entry |
| `status` | Show task counts, Little's Law, Kingman wait time, budget/overhead, breakers, and DLQ count |
| `dlq` | Inspect Dead-Letter Queue entries and causation traces |
| `heartbeat` | Record an `agent.heartbeat` lifecycle event |
| `validate` | Validate JSON against `envelope`, `verifier`, `error_frame`, `event`, or `plan` schemas |
| `scan-secrets` | Redacting secret scan for Verifier Gate (c) |
| `cache-get` | Query the shared Tier 1 cache directly |

## Repository Structure

```text
team-of-agents/
├── SKILL.md                  # Root skill manifest (Antigravity bindings + runbook)
├── README.md                 # Overview, diagram, quickstart & CLI reference
├── LICENSE                   # MIT License
├── .github/workflows/ci.yml  # Automated test & schema validation CI
├── references/
│   ├── defaults.json         # Overridable policy defaults
│   ├── protocol.md           # Platform-agnostic protocol specification
│   ├── roles.md              # Role boundaries & prompt contracts (all 5 roles)
│   └── schemas/              # JSON Schema Draft 2020-12 definitions
├── scripts/
│   ├── toa.py                # CLI entry point
│   ├── runtime.py            # Closed-loop orchestration engine
│   ├── or_engine.py          # Little's Law, Kingman G/G/1, DBR & budget ledger
│   ├── storage.py            # Atomic JSON/JSONL, locks, blob:// store & Tier 1 cache
│   ├── fault_tolerance.py    # Backoff + jitter, circuit breaker & error triage
│   ├── hygiene.py            # Sensitive-data secret scanner (redacting)
│   └── schemas.py            # Zero-dependency JSON Schema validator
└── tests/
    └── test_toa.py           # Unit & end-to-end closed-loop tests
```

## Using as an Agent Skill

This repository has [`SKILL.md`](./SKILL.md) at the root, so it doubles directly as a skill directory. Core protocol and schemas in [`references/`](./references/) are platform-agnostic; `SKILL.md` includes ready-to-use bindings for Antigravity subagents.

## Default Policy Thresholds

All defaults live in [`references/defaults.json`](./references/defaults.json) and can be overridden with `--policy-file`:

- `wip_max`: `3`
- `rho_max`: `0.80`
- `overhead_max_ratio`: `0.15` (15%)
- `qa_reserve_ratio`: `0.15` (15%)
- `max_retries`: `2`, `max_revisions`: `2`
- `backoff_base_ms`: `500`, `backoff_cap_ms`: `10000`
- `circuit_breaker_threshold`: `3` consecutive faults, cooldown `30000` ms
- `default_ttl_ms`: `30000` ms, `cache_ttl_ms`: `86400000` ms (24 hours)

## License

[MIT](./LICENSE)
