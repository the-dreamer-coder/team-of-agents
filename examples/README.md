# Team of Agents (TOA) — Ready-Made Starter Templates

Try TOA in **under 1 minute** using any of these three zero-dependency examples (run from the repo root):

| Template | Best For | Key TOA Features Showcased |
| --- | --- | --- |
| [`research-and-cite/`](./research-and-cite/) | Grounded briefs & reports | Independent gather step → verified synthesis, citations, auto token counting |
| [`safe-code-change/`](./safe-code-change/) | Parallel code edits | Two-lane adaptive WIP, lock-until-PASS on `registry.py`, single integrator |
| [`document-review/`](./document-review/) | Policy / QA reviews | Automatic secret-leak detection, tone & clarity check, visual HTML report |

## 1-Minute Demo (Document Review + Visual HTML Report)

```bash
# 1. Start a run
python3 scripts/toa.py init \
  --run-id demo_review \
  --goal "Review release announcement for tone, facts, and leaked secrets" \
  --constraints "no leaked secrets" "under 150 words" \
  --budget 10000

# 2. Route (auto-skips Planner because it's a small 1-4 task run!)
python3 scripts/toa.py route --run-id demo_review --complexity auto --tasks 2

# 3. Register the ready-made plan
python3 scripts/toa.py plan --run-id demo_review --file examples/document-review/plan.json

# 4. Pull the first ready task
python3 scripts/toa.py dispatch --run-id demo_review

# 5. Submit output (automatically scans for the fake key AND auto-estimates tokens!)
python3 scripts/toa.py submit-worker \
  --run-id demo_review \
  --task-id t1_secret_check \
  --uri blob://outputs/t1_secret_check.md \
  --file examples/document-review/sample_doc.md

# 6. Generate a clean offline HTML dashboard
python3 scripts/toa.py report --run-id demo_review --out demo_report.html
```

*(Open `demo_report.html` in any browser to see tasks, budget bar, secret scan status, and cache savings — 100% offline!)*
