<p align="center">
  <img src="./assets/toa-logo.svg" alt="Team of Agents (TOA) logo" width="112" height="112" />
</p>

<h1 align="center">Team of Agents (TOA)</h1>

<p align="center">
  <strong>Use it immediately in ANY AI chat — zero setup, no Python required.</strong><br/>
  Optional zero-dependency Python CLI included for persistent budgets, caching, secret scanning &amp; HTML reports.
</p>

Instead of letting AI agents chatter freely in circles (which burns tokens fast and compounds mistakes), **TOA** uses a disciplined **5-role hub-and-spoke loop**, automatic workload limits, a single shared token budget, surgical rework on only the failing step, and a four-gate quality check before anything reaches the user.

## Instant Start (Zero Setup — Any AI Chat)

1. Load [`SKILL.md`](./SKILL.md) in **Claude, ChatGPT, Cursor, Codex, Antigravity, or Agensi**.
2. Paste any ready-made prompt from [`references/prompts.md`](./references/prompts.md) (fact-check briefs, secret/safety checks, multi-step plans, code reviews, or surgical edits).
3. TOA automatically skips unnecessary overhead on tiny 1-step questions, scopes every step tightly, and runs a 4-gate check before replying.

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
- **Tier 1 Exact Cache + "File Changed" Check**: Canonical JSON + SHA-256 key of normalized `{ goal, constraints, input_refs }` with optional TTL expiry (0 LLM calls on repeat requests) plus SHA-256 content fingerprints of referenced local files so stale cache entries automatically invalidate when a source file changes.
- **Partial Subtask Reuse (`SubtaskCache`)**: Clean `PASS` subtasks are cached individually under `<state_dir>/subtask_cache/`. If a plan re-runs and only one downstream step changed, already-verified upstream subtasks are reused instantly (`0` worker calls, `0` verifier calls, `0` tokens) while upstream file changes automatically invalidate dependent tasks.
- **Two-Lane Adaptive WIP (Queuing Control)**:
  - **Independent Worker Lane**: lets independent specialized workers run wide in parallel (default `independent_wip_max: 12`) with zero artificial throttle.
  - **Shared / Drum Lane**: tightly paces tasks touching shared resources or dependencies (default `shared_wip_max: 3`, `rho_max: 0.80`) with collision locks held **until QA emits `PASS`** (including during `REVISE` rework) so two workers never collide or overwrite unverified edits.
  - **QA Buffer Backpressure**: pauses new dispatches only when waiting reviews hit `qa_buffer_max: 6`, keeping Little's Law (`L = λW`) and Kingman G/G/1 wait times bounded at the bottleneck.
- **Shared Budget Ledger + Auto Token Counting**: One hard cap across all five roles, a protected QA reserve (`15%` default for Verifier + Decider), and orchestrator overhead throttling above `15%`. Omit `--tokens` on `submit-worker`, `complete-worker`, or `verify` to automatically estimate tokens (`ceil(len(text) / 4)`), tracked separately from exact counts (`spend_sources: {"exact", "estimated"}`).
- **One-Click Visual HTML Report**: `python3 scripts/toa.py report --run-id <id> --out report.html` generates a zero-dependency, offline dashboard showing task progress, budget/QA reserve bars, overhead %, secret scan status, cache token savings, role spend bars, recent events, and DLQ alerts.
- **Canonical Envelopes & JSON Schemas**: Draft 2020-12 schemas in [`references/schemas/`](./references/schemas/) validated locally by [`scripts/schemas.py`](./scripts/schemas.py).
- **Path-Safe Artifacts & Secret Scan**: `blob://` references resolve strictly inside each run's `artifacts/` folder with SHA-256 integrity checks, plus an automated regex secret scanner for Verifier Gate (c).
- **Token-Diet CLI Output**: Operational commands print tiny single-line JSON confirmations by default (full validated envelopes stay persisted on disk in `messages.jsonl`), keeping manager-AI bookkeeping overhead minimal. Pass `--verbose` (or run `status`) whenever you want full telemetry.
- **Fault Tolerance**: Exponential backoff with jitter, per-agent circuit breaker, optimistic version locking (`expected_version`), append-only lifecycle events (`events.jsonl`), and Dead-Letter Queue (`dlq.jsonl`) with full causation traces.

## When to Use TOA vs. Open-Board Swarms (e.g., `/swarm`)

| Need | Best Fit |
| --- | --- |
| Strict shared budget + protected 15% QA reserve | **TOA** |
| Mandatory 4-gate QA & secret-leak blocking | **TOA** |
| Exact repeat requests at zero AI cost (Tier 1 Cache + file check) | **TOA** |
| Partial reuse of unchanged verified subtasks | **TOA** |
| Surgical rework on only the failing step + DLQ traces | **TOA** |
| Parallel specialized subtasks with no shared edits (up to 12 wide) | **TOA** |
| Up to 20 agents openly collaborating on a shared message board | **Open swarm (`/swarm`)** |
| Simultaneous code edits on isolated git branch clones | **Open swarm (`/swarm`)** |
| Mid-run model switching while preserving worker chat history | **Open swarm (`/swarm`)** |

## Quickstart & Starter Templates

Requirements: Python 3.10+ (nothing else to install).

Want to try TOA in under a minute? Check out the 3 ready-made starter templates in [`examples/`](./examples/):
- [`examples/research-and-cite/`](./examples/research-and-cite/) — grounded brief with citations
- [`examples/safe-code-change/`](./examples/safe-code-change/) — parallel edits with lock-until-PASS on a shared file
- [`examples/document-review/`](./examples/document-review/) — release note review with automatic fake-key secret detection + HTML report

```bash
# 1. Try a FULL verified TOA run in 1 second (no API key needed!)
python3 scripts/toa.py run \
  --goal "Summarize Q4 launch memo" \
  --input-files examples/research-and-cite/source_q4.txt \
  --report demo_report.html

# Or run it live on Gemini / OpenAI / Anthropic (zero installs — reads your env var!)
# GEMINI_API_KEY=... python3 scripts/toa.py run --provider gemini --goal "..." --input-files notes.md

# 2. Run the automated test suite
python3 -m unittest discover -s tests -v

# 3. Start a step-by-step run (compact JSON output by default)
python3 scripts/toa.py init \
  --goal "Summarize quarterly metrics with citations" \
  --constraints "cite sources" "under 300 words" \
  --budget 20000

# 4. Route (Tier 1 cache -> Tier 2 for small 1-4 task runs, Tier 3 for complex)
python3 scripts/toa.py route --run-id <correlation_id> --tasks 3

# 5. Generate a zero-dependency offline visual HTML dashboard
python3 scripts/toa.py report --run-id <correlation_id> --out report.html

# 6. Inspect live OR metrics, per-lane WIP, budget ledger, USD cost & DLQ
python3 scripts/toa.py --verbose status --run-id <correlation_id>

# 7. Scan or automatically redact leaked secrets (API keys, Stripe, JWTs, DB URLs)
python3 scripts/toa.py scan-secrets --file path/to/output.md
python3 scripts/toa.py redact --file path/to/notes.txt --out clean_notes.txt
```

## CLI Commands

Global flags: `--state-dir <path>` (default `.toa`), `--quiet` (ultra-minimal single-line JSON dropping echoed `description`/`constraints` while always preserving errors, secret `findings`, and `patch_directives`), `--verbose` (full pretty-printed telemetry instead of compact token-diet output).

| Command | Purpose |
| --- | --- |
| `run` | **One-command runner:** parallel closed-loop TOA run with scoped file context, upstream `blob://` handoffs, exact tokens, USD cost, retries/DLQ, and optional `--report` (`mock`, `gemini`, `openai`, `anthropic`) |
| `resume` | Resume an interrupted or errored `run` without re-paying for already-verified tasks |
| `init` | Create a new run with goal, constraints, budget, deadline, and optional policy overrides |
| `route` | Decider Tier 1 cache check (with file-change detection) and Tier 2 (`--tasks` 1–4 skips Planner) / Tier 3 routing |
| `plan` | Validate and register a Planner DAG (reuses cached verified subtasks unless `--no-subtask-cache`) |
| `dispatch` | Coordinator two-lane DBR pull-gate: assign the next ready subtask (with lock-until-PASS collision locks) |
| `submit-worker` | **Fast single-shot:** store `blob://` artifact, complete Worker (auto-estimates `--tokens` if omitted), run secret scan, and emit Verifier handoff |
| `artifact-put` / `artifact-get` | Store or read path-safe `blob://` artifacts with SHA-256 integrity verification |
| `complete-worker` | Record Worker output & spend (auto-estimates `--tokens` if omitted) and emit compact Verifier handoff |
| `verify` | Validate Verifier verdict, run secret scan, buffer & cache clean `PASS` (unless `--no-subtask-cache`), trigger surgical `REVISE`, or `ESCALATE` |
| `fail` | Record structured error frame, update circuit breaker, compute backoff, or route to DLQ |
| `finalize` | Decider sign-off (only when all tasks are `PASS`) and write Tier 1 cache entry |
| `report` | Generate a self-contained, offline HTML run summary dashboard with USD cost & cache savings (`--out <path>`) |
| `status` | Show task counts, per-lane WIP (`independent`, `shared`, `qa_buffer`), OR metrics, budget (`spend_sources`), USD `cost`, cache savings, breakers, and DLQ |
| `dlq` | Inspect Dead-Letter Queue entries and causation traces |
| `heartbeat` | Record an `agent.heartbeat` lifecycle event |
| `validate` | Validate JSON against `envelope`, `verifier`, `error_frame`, `event`, or `plan` schemas |
| `scan-secrets` | Redacting secret scan for Verifier Gate (c) (API keys, Stripe, JWTs, DB URLs, Slack, SendGrid, Twilio, private keys) |
| `redact` | Mask detected secrets safely in a file before handing it to another agent |
| `cache-get` | Query the shared Tier 1 cache directly (honors file-change fingerprints) |

## Repository Structure

```text
team-of-agents/
├── SKILL.md                  # Root skill manifest (Antigravity bindings + runbook)
├── README.md                 # Overview, diagram, quickstart & CLI reference
├── LICENSE                   # MIT License
├── .github/workflows/ci.yml  # Automated test & schema validation CI
├── assets/                   # Vector SVG + dark/light logo images
│   ├── toa-logo.svg
│   ├── toa-logo-dark.jpg
│   └── toa-logo-light.jpg
├── examples/                 # 3 ready-made starter templates & 1-minute demo
│   ├── README.md
│   ├── research-and-cite/
│   ├── safe-code-change/
│   └── document-review/
├── references/
│   ├── prompts.md            # 5 copy-paste zero-setup everyday prompts
│   ├── checklists.md         # Plain-English Verifier QA checklists
│   ├── cli.md                # Optional Python CLI runbook (progressive disclosure)
│   ├── defaults.json         # Overridable policy defaults & USD model pricing
│   ├── protocol.md           # Platform-agnostic protocol specification
│   ├── roles.md              # Role boundaries & prompt contracts (all 5 roles)
│   └── schemas/              # JSON Schema Draft 2020-12 definitions
├── scripts/
│   ├── toa.py                # CLI entry point (compact default + --quiet / --verbose)
│   ├── runner.py             # One-command runner (mock, Gemini, OpenAI, Anthropic)
│   ├── runtime.py            # Closed-loop orchestration engine
│   ├── pricing.py            # USD cost & cache-savings calculator
│   ├── or_engine.py          # Little's Law, Kingman G/G/1, two-lane DBR & budget ledger
│   ├── storage.py            # Locked atomic JSON/JSONL, idempotency, blob:// & caches
│   ├── report.py             # Offline self-contained HTML dashboard generator
│   ├── fault_tolerance.py    # Backoff + jitter, circuit breaker & error triage
│   ├── hygiene.py            # Secret scanner & auto-redactor
│   └── schemas.py            # Zero-dependency JSON Schema validator
└── tests/
    └── test_toa.py           # Unit & end-to-end closed-loop tests
```

## Using as an Agent Skill

This repository has [`SKILL.md`](./SKILL.md) at the root, so it doubles directly as a skill directory. Core protocol and schemas in [`references/`](./references/) are platform-agnostic; `SKILL.md` includes ready-to-use bindings for Antigravity subagents.

## Default Policy Thresholds

All defaults live in [`references/defaults.json`](./references/defaults.json) and can be overridden with `--policy-file`:

- `independent_wip_max`: `12` (parallel independent specialists)
- `shared_wip_max` / `wip_max`: `3` (shared Drum lane)
- `qa_buffer_max`: `6` (max outputs waiting for Verifier before pausing dispatches)
- `rho_max`: `0.80` (applies to the shared Drum lane)
- `tier2_max_subtasks`: `4`, `tier2_max_estimated_tokens`: `6000` (skip Planner on small runs)
- `overhead_max_ratio`: `0.15` (15%)
- `qa_reserve_ratio`: `0.15` (15%)
- `max_retries`: `2`, `max_revisions`: `2`
- `backoff_base_ms`: `500`, `backoff_cap_ms`: `10000`
- `circuit_breaker_threshold`: `3` consecutive faults, cooldown `30000` ms
- `default_ttl_ms`: `30000` ms, `cache_ttl_ms`: `86400000` ms (24 hours)

## Author

Created and maintained by [@the-dreamer-coder](https://github.com/the-dreamer-coder).

## License

[MIT](./LICENSE)
