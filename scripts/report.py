"""Zero-dependency self-contained HTML run summary generator for TOA."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from .or_engine import compute_budget_summary, compute_two_lane_metrics
from .pricing import summarize_run_cost
from .storage import RunStore, read_jsonl

_STATUS_COLORS = {
    "verified": "#10b981",
    "completed": "#10b981",
    "completed_from_cache": "#0ea5e9",
    "ready_to_finalize": "#0ea5e9",
    "cached": "#0ea5e9",
    "in_progress": "#f59e0b",
    "awaiting_verification": "#8b5cf6",
    "ready": "#64748b",
    "escalated": "#ef4444",
    "failed": "#ef4444",
    "initialized": "#64748b",
    "routed": "#64748b",
    "planned": "#64748b",
    "running": "#f59e0b",
}


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _badge(label: str, color: str) -> str:
    return (
        f'<span class="badge" style="background:{color}22;color:{color};'
        f'border:1px solid {color}55">{_esc(label)}</span>'
    )


def render_run_html(state_root: Path, correlation_id: str) -> str:
    """Render a clean, offline-friendly HTML dashboard for a TOA run."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    policy = state["policy"]
    cost = summarize_run_cost(state)
    tasks = list(state.get("tasks", {}).values())
    events = read_jsonl(store.events_path)
    dlq = read_jsonl(store.dlq_path)
    budget = compute_budget_summary(state["total_budget"], state["spend_by_role"], policy)

    ind_wip = sum(1 for t in tasks if t["status"] == "in_progress" and t.get("lane") == "independent")
    sh_wip = sum(1 for t in tasks if t["status"] == "in_progress" and t.get("lane") != "independent")
    awaiting_qa = sum(1 for t in tasks if t["status"] == "awaiting_verification")
    lanes = compute_two_lane_metrics(
        independent_wip=ind_wip, shared_wip=sh_wip, awaiting_qa=awaiting_qa, policy=policy
    )

    verified_count = sum(1 for t in tasks if t["status"] == "verified")
    cached_count = sum(1 for t in tasks if t.get("cached_hit"))
    tokens_saved = int(state.get("cache_tokens_saved", 0))
    if state.get("tier") == "TIER_1_CACHE" and tokens_saved == 0:
        tokens_saved = int(state.get("total_budget", 0))
    secret_issues = sum(1 for t in tasks if t.get("secret_clean") is False)
    total_budget = max(1, int(budget["total_budget"]))
    spent_pct = min(100.0, 100.0 * budget["total_spent"] / total_budget)
    reserve_pct = min(100.0, 100.0 * budget["qa_reserve_target"] / total_budget)
    overhead_pct = round(budget["overhead_ratio"] * 100, 1)
    overhead_cap_pct = round(budget["overhead_max_ratio"] * 100, 1)
    spend_sources = state.get("spend_sources", {"exact": 0, "estimated": 0})

    status_key = state.get("status", "unknown")
    status_color = _STATUS_COLORS.get(status_key, "#64748b")

    # Task rows
    task_rows = []
    for t in tasks:
        st = t.get("status", "ready")
        display_status = "cached" if t.get("cached_hit") else st
        s_color = _STATUS_COLORS.get(display_status, "#64748b")
        score = t.get("last_verdict", {}).get("score") if t.get("last_verdict") else None
        score_str = f"{score:.2f}" if isinstance(score, (int, float)) else "—"
        locks = ", ".join(t.get("shared_resources") or []) or "—"
        if t.get("secret_clean") is True:
            sec_html = _badge("clean", "#10b981")
        elif t.get("secret_clean") is False:
            sec_html = _badge("flagged", "#ef4444")
        else:
            sec_html = '<span class="muted">—</span>'
        saved_str = f"+{t['tokens_saved']:,}" if t.get("tokens_saved") else "—"
        task_rows.append(
            "<tr>"
            f"<td><strong>{_esc(t['task_id'])}</strong><div class='sub'>{_esc(t.get('description',''))}</div></td>"
            f"<td>{_esc(t.get('lane','shared'))}</td>"
            f"<td>{_badge(display_status, s_color)}</td>"
            f"<td>{int(t.get('attempts',0))} / {int(t.get('revisions',0))}</td>"
            f"<td>{_esc(score_str)}</td>"
            f"<td>{sec_html}</td>"
            f"<td>{_esc(locks)}</td>"
            f"<td>{_esc(saved_str)}</td>"
            f"<td class='mono'>{_esc(t.get('artifact_uri') or '—')}</td>"
            "</tr>"
        )
    if not task_rows:
        note = "Answered directly from Tier 1 Cache (0 worker tasks needed)." if status_key == "completed_from_cache" else "No tasks registered yet."
        task_rows.append(f"<tr><td colspan='9' class='muted'>{_esc(note)}</td></tr>")

    # Role spend bars
    role_bars = []
    max_role = max([int(v) for v in budget["spend_by_role"].values()] + [1])
    for role in ("decider", "planner", "coordinator", "worker", "verifier"):
        val = int(budget["spend_by_role"].get(role, 0))
        width = 100.0 * val / max_role
        bar_color = "#6366f1" if role in ("decider", "planner", "coordinator") else ("#10b981" if role == "worker" else "#8b5cf6")
        role_bars.append(
            "<div class='bar-row'>"
            f"<span class='bar-label'>{_esc(role.title())}</span>"
            "<div class='bar-track'>"
            f"<div class='bar-fill' style='width:{width:.1f}%;background:{bar_color}'></div>"
            "</div>"
            f"<span class='bar-val'>{val:,} tok</span>"
            "</div>"
        )

    # Recent events
    event_items = []
    for ev in events[-15:]:
        event_items.append(
            "<tr>"
            f"<td class='mono'>{_esc(ev.get('event_id',''))}</td>"
            f"<td>{_badge(ev.get('event_type',''), '#64748b')}</td>"
            f"<td>{_esc(ev.get('actor',''))}</td>"
            f"<td>{_esc(ev.get('task_id') or '—')}</td>"
            f"<td class='mono muted'>{_esc(ev.get('timestamp',''))}</td>"
            "</tr>"
        )
    if not event_items:
        event_items.append("<tr><td colspan='5' class='muted'>No lifecycle events recorded.</td></tr>")

    # DLQ section
    dlq_html = ""
    if dlq:
        rows = "".join(
            f"<li><strong>{_esc(d.get('dlq_id'))}</strong> ({_esc(d.get('task_id'))} / {_esc(d.get('agent_id'))}): {_esc(d.get('reason'))}</li>"
            for d in dlq
        )
        dlq_html = f"<section class='card alert'><h2>Dead-Letter Queue ({len(dlq)})</h2><ul>{rows}</ul></section>"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>TOA Run Report — {_esc(correlation_id)}</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #f8fafc; --muted: #94a3b8; --accent: #38bdf8;
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #f8fafc; --card: #ffffff; --border: #e2e8f0;
      --text: #0f172a; --muted: #64748b; --accent: #0284c7;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 28px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.5;
  }}
  .wrap {{ max-width: 1120px; margin: 0 auto; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 24px; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  h2 {{ margin: 0 0 14px; font-size: 16px; letter-spacing: 0.01em; }}
  .goal {{ margin: 0; color: var(--muted); max-width: 780px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(195px, 1fr)); gap: 14px; margin-bottom: 18px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 18px; }}
  .alert {{ border-color: #ef444466; }}
  .kpi-label {{ font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }}
  .kpi-val {{ font-size: 26px; font-weight: 700; margin: 6px 0 4px; }}
  .kpi-sub {{ font-size: 12px; color: var(--muted); }}
  .badge {{ display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; white-space: nowrap; }}
  .progress {{ position: relative; height: 12px; border-radius: 999px; background: #47556933; overflow: hidden; margin: 10px 0 6px; }}
  .progress-fill {{ height: 100%; background: linear-gradient(90deg, #10b981, #38bdf8); border-radius: 999px; }}
  .progress-reserve {{ position: absolute; right: 0; top: 0; height: 100%; background: #8b5cf655; border-left: 2px solid #8b5cf6; }}
  .bar-row {{ display: grid; grid-template-columns: 105px 1fr 90px; align-items: center; gap: 12px; margin-bottom: 10px; }}
  .bar-label {{ font-size: 13px; color: var(--muted); }}
  .bar-track {{ height: 10px; background: #47556933; border-radius: 999px; overflow: hidden; }}
  .bar-fill {{ height: 100%; border-radius: 999px; }}
  .bar-val {{ font-size: 13px; text-align: right; font-variant-numeric: tabular-nums; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 10px 8px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }}
  th {{ color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }}
  .sub {{ color: var(--muted); font-size: 12px; margin-top: 2px; max-width: 300px; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }}
  .muted {{ color: var(--muted); }}
  .two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }}
  @media (max-width: 780px) {{ .two-col {{ grid-template-columns: 1fr; }} }}
  footer {{ text-align: center; color: var(--muted); font-size: 12px; margin-top: 12px; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Team of Agents (TOA) — Run Summary</h1>
      <p class="goal">{_esc(state.get('goal',''))}</p>
    </div>
    <div style="text-align:right">
      {_badge(status_key, status_color)}
      <div class="mono muted" style="margin-top:6px">{_esc(correlation_id)} · {_esc(state.get('tier') or 'unrouted')} · v{int(state.get('version',0))}</div>
    </div>
  </header>

  <section class="grid">
    <div class="card">
      <div class="kpi-label">Tasks Verified</div>
      <div class="kpi-val">{verified_count} / {len(tasks)}</div>
      <div class="kpi-sub">{cached_count} reused from partial cache</div>
    </div>
    <div class="card">
      <div class="kpi-label">Budget Used</div>
      <div class="kpi-val">{budget['total_spent']:,} / {budget['total_budget']:,}</div>
      <div class="kpi-sub">exact: {int(spend_sources.get('exact',0)):,} · est: {int(spend_sources.get('estimated',0)):,}</div>
    </div>
    <div class="card">
      <div class="kpi-label">Orchestrator Overhead</div>
      <div class="kpi-val">{overhead_pct}%</div>
      <div class="kpi-sub">Target cap: {overhead_cap_pct}% ({budget['orchestrator_spent']:,} tok)</div>
    </div>
    <div class="card">
      <div class="kpi-label">Cache Savings</div>
      <div class="kpi-val">{tokens_saved:,} tok</div>
      <div class="kpi-sub">Est. saved: ${cost['saved_usd']:.4f} · Secrets: {secret_issues} · DLQ: {len(dlq)}</div>
    </div>
    <div class="card">
      <div class="kpi-label">Model Cost (USD)</div>
      <div class="kpi-val">${cost['cost_usd']:.4f}</div>
      <div class="kpi-sub">{_esc(cost['model'])} · {_esc(cost['cost_basis'])}</div>
    </div>
  </section>

  <section class="card">
    <h2>Shared Budget &amp; Protected QA Reserve ({int(policy.get('qa_reserve_ratio',0.15)*100)}%)</h2>
    <div class="progress">
      <div class="progress-fill" style="width:{spent_pct:.1f}%"></div>
      <div class="progress-reserve" style="width:{reserve_pct:.1f}%" title="Protected QA reserve"></div>
    </div>
    <div class="kpi-sub">
      Remaining total: <strong>{budget['remaining_total']:,}</strong> tok ·
      Remaining execution: <strong>{budget['remaining_execution_budget']:,}</strong> tok ·
      Protected QA reserve left: <strong>{budget['qa_reserve_remaining']:,}</strong> tok ·
      Independent WIP: {lanes['independent']['active_wip']}/{lanes['independent']['wip_max']} ·
      Shared WIP: {lanes['shared']['active_wip']}/{lanes['shared']['wip_max']} ·
      QA buffer: {lanes['qa_buffer']['awaiting_qa']}/{lanes['qa_buffer']['qa_buffer_max']}
    </div>
  </section>

  {dlq_html}

  <section class="card">
    <h2>Tasks &amp; Verification</h2>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr><th>Task</th><th>Lane</th><th>Status</th><th>Try / Rev</th><th>Score</th><th>Secrets</th><th>Locks</th><th>Saved</th><th>Artifact</th></tr>
        </thead>
        <tbody>{''.join(task_rows)}</tbody>
      </table>
    </div>
  </section>

  <div class="two-col">
    <section class="card">
      <h2>Spend by Role</h2>
      {''.join(role_bars)}
    </section>
    <section class="card">
      <h2>Recent Lifecycle Events ({len(events)} total)</h2>
      <div style="overflow-x:auto">
        <table>
          <thead><tr><th>ID</th><th>Event</th><th>Actor</th><th>Task</th><th>Time</th></tr></thead>
          <tbody>{''.join(event_items)}</tbody>
        </table>
      </div>
    </section>
  </div>

  <footer>Generated offline by <strong>Team of Agents (TOA)</strong> · Updated {_esc(state.get('updated_at',''))}</footer>
</div>
</body>
</html>
"""


def write_run_report(
    state_root: Path,
    correlation_id: str,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Generate and write a self-contained HTML dashboard for a run."""
    store = RunStore(state_root, correlation_id)
    target = out_path if out_path is not None else (store.run_dir / "report.html")
    content = render_run_html(state_root, correlation_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {
        "correlation_id": correlation_id,
        "report_path": str(target),
        "size_bytes": len(content.encode("utf-8")),
    }
