# Team of Agents (TOA) — Optional Python CLI Engine

Only needed when you want **persistent disk state, SHA-256 caching, automatic
secret redaction, USD cost tracking, or offline HTML reports**. Pure Python 3.10+
stdlib — zero `pip install`.

## One-Command Run (Fastest)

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

## Global Flags

- `--state-dir <path>` — state directory (default `.toa`)
- `--quiet` — drops echoed `description`/`constraints` while always preserving errors, secret `findings`, and `patch_directives`
- `--verbose` — full pretty-printed telemetry JSON

## Step-by-Step Control Mode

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

Other helpers: `fail`, `status`, `dlq`, `heartbeat`, `validate`, `scan-secrets`, `cache-get`, `artifact-put`, `artifact-get`.
