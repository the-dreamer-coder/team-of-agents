#!/usr/bin/env python3
"""Zero-dependency CLI for the Team of Agents (TOA) framework."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Support direct execution via `python3 scripts/toa.py` from any cwd.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.hygiene import redact_text, scan_text
from scripts.report import write_run_report
from scripts.runner import execute_run
from scripts.runtime import (
    apply_verdict,
    complete_worker,
    dispatch_next,
    finalize_run,
    get_status,
    init_run,
    log_heartbeat,
    record_failure,
    register_plan,
    route_run,
    submit_worker,
)
from scripts.schemas import SCHEMA_FILES, SchemaValidationError, validate_instance
from scripts.storage import (
    RunStore,
    Tier1Cache,
    UnsafeArtifactURIError,
    VersionConflictError,
    read_jsonl,
)


def _read_json_arg(path_str: str) -> Any:
    path = Path(path_str)
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _print_json(data: Any, *, verbose: bool = False) -> None:
    if verbose:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(json.dumps(data, sort_keys=True, separators=(",", ":")))


def _compact_brief(brief: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "task_id": brief["task_id"],
        "description": brief["description"],
        "lane": brief.get("lane", "shared"),
    }
    for key in (
        "constraints",
        "allowed_tools",
        "input_refs",
        "evidence_refs",
        "patch_directives",
        "shared_resources",
    ):
        val = brief.get(key)
        if val:
            out[key] = val
    if int(brief.get("attempt", 1)) > 1:
        out["attempt"] = brief["attempt"]
    return out


def _compact_handoff(handoff: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "task_id": handoff["task_id"],
        "ref": handoff["candidate_output_ref"],
    }
    if handoff.get("constraints"):
        out["constraints"] = handoff["constraints"]
    if handoff.get("evidence_refs"):
        out["evidence_refs"] = handoff["evidence_refs"]
    return out


def _compact_result(cmd: str, data: dict[str, Any]) -> dict[str, Any]:
    """Strip verbose telemetry from operational CLI output to minimize context tokens."""
    if cmd == "init":
        return {
            "run_id": data["correlation_id"],
            "status": data["status"],
            "budget": data["budget"]["total_budget"],
            "qa_reserve": data["budget"]["qa_reserve_target"],
        }
    if cmd == "route":
        tier = data["tier"]
        if tier == "TIER_1_CACHE":
            return {
                "tier": tier,
                "next": data["next_role"],
                "llm_calls": 0,
                "result": data["cached_result"],
            }
        if tier == "REJECTED_ADMISSION":
            return {
                "tier": tier,
                "admitted": False,
                "reasons": data["reasons"],
            }
        return {
            "tier": tier,
            "next": data["next_role"],
            "admitted": data["admitted"],
        }
    if cmd == "plan":
        out = {
            "plan_id": data["plan_id"],
            "tasks": data["task_count"],
            "est_tok": data["estimated_worker_tokens"],
            "rem_exec": data["budget"]["remaining_execution_budget"],
        }
        if data.get("cached_tasks"):
            out["cached"] = data["cached_tasks"]
            out["saved_tok"] = data["cache_tokens_saved"]
        return out
    if cmd == "dispatch":
        if not data["dispatched"]:
            out = {"ok": False, "reason": data["reason"]}
            if data.get("task_id"):
                out["task"] = data["task_id"]
            return out
        lane = data["lane"]
        lane_stats = data["lanes"][lane]
        out = {
            "ok": True,
            "task": data["task_id"],
            "agent": data["agent_id"],
            "lane": lane,
            "wip": f"{lane_stats['active_wip'] + 1}/{lane_stats['wip_max']}",
            "brief": _compact_brief(data["worker_brief"]),
        }
        if data.get("warnings"):
            out["warnings"] = data["warnings"]
        return out
    if cmd == "artifact-put":
        return {
            "uri": data["uri"],
            "bytes": data["size_bytes"],
            "sha256": data["sha256"][:12],
        }
    if cmd == "complete-worker":
        return {
            "task": data["task_id"],
            "status": data["status"],
            "tok": data["tokens_used"],
            "tok_src": data["tokens_source"],
            "handoff": _compact_handoff(data["verifier_handoff"]),
        }
    if cmd == "submit-worker":
        scan = data["secret_scan"]
        out = {
            "task": data["task_id"],
            "status": data["status"],
            "clean": scan["clean"],
            "tok": data["tokens_used"],
            "tok_src": data["tokens_source"],
            "handoff": _compact_handoff(data["verifier_handoff"]),
            "worker_tok": data["budget"]["spend_by_role"].get("worker", 0),
        }
        if not scan["clean"]:
            out["findings"] = scan["findings"]
        return out
    if cmd == "verify":
        out = {
            "task": data["task_id"],
            "verdict": data["verdict"],
            "status": data["task_status"],
            "all_verified": data["all_verified"],
        }
        if data.get("tokens_source") == "estimated":
            out["tok_est"] = data["tokens_used"]
        scan = data.get("secret_scan")
        if scan and not scan["clean"]:
            out["secret_clean"] = False
        if data.get("dlq_entry"):
            out["dlq"] = data["dlq_entry"]["dlq_id"]
        return out
    if cmd == "fail":
        out = {
            "task": data["task_id"],
            "action": data["action"],
            "status": data["task_status"],
            "delay_ms": data["retry_delay_ms"],
        }
        if data.get("circuit_breaker_tripped"):
            out["breaker_tripped"] = True
        if data.get("dlq_entry"):
            out["dlq"] = data["dlq_entry"]["dlq_id"]
        return out
    if cmd == "finalize":
        out = {
            "status": data["status"],
            "artifacts": data["delivery"]["artifacts"],
            "spent": data["budget"]["total_spent"],
            "overhead_pct": round(data["budget"]["overhead_ratio"] * 100, 2),
        }
        if data.get("cache_tokens_saved"):
            out["saved_tok"] = data["cache_tokens_saved"]
        return out
    if cmd == "report":
        return {
            "ok": True,
            "report": data["report_path"],
            "bytes": data["size_bytes"],
        }
    if cmd in ("run", "resume"):
        out = {
            "run_id": data["correlation_id"],
            "tier": data["tier"],
            "status": data["status"],
            "cache_hit": data["cache_hit"],
            "llm_calls": data["llm_calls"],
            "tokens": data["total_tokens"],
            "cost_usd": data["cost"]["cost_usd"],
            "output": data["output"],
        }
        if data.get("skipped_verified"):
            out["skipped_verified"] = data["skipped_verified"]
        if data.get("failed_tasks"):
            out["failed_tasks"] = data["failed_tasks"]
        if data.get("report_path"):
            out["report"] = data["report_path"]
        return out
    if cmd == "heartbeat":
        return {
            "ok": True,
            "event": data["event_type"],
            "agent": data["actor"],
        }
    return data


def _quiet_result(cmd: str, data: dict[str, Any]) -> dict[str, Any]:
    """Ultra-minimal JSON for orchestrators that already hold task descriptions/constraints.

    Always preserves safety warnings (secret findings), rework patch_directives,
    DLQ references, circuit breaker trips, and denial reasons.
    """
    if cmd == "init":
        return {"run_id": data["correlation_id"], "ok": True}
    if cmd == "route":
        if data["tier"] == "TIER_1_CACHE":
            return {"tier": data["tier"], "llm_calls": 0, "result": data["cached_result"]}
        if data["tier"] == "REJECTED_ADMISSION":
            return {"tier": data["tier"], "admitted": False, "reasons": data["reasons"]}
        return {"tier": data["tier"], "next": data["next_role"]}
    if cmd == "plan":
        out: dict[str, Any] = {"ok": True, "tasks": data["task_count"]}
        if data.get("cached_tasks"):
            out["cached"] = data["cached_tasks"]
            out["saved_tok"] = data["cache_tokens_saved"]
        return out
    if cmd == "dispatch":
        if not data["dispatched"]:
            out = {"ok": False, "reason": data["reason"]}
            if data.get("task_id"):
                out["task"] = data["task_id"]
            return out
        lane = data["lane"]
        lane_stats = data["lanes"][lane]
        out = {
            "ok": True,
            "task": data["task_id"],
            "lane": lane,
            "wip": f"{lane_stats['active_wip'] + 1}/{lane_stats['wip_max']}",
        }
        brief = data.get("worker_brief", {})
        if brief.get("patch_directives"):
            out["patch_directives"] = brief["patch_directives"]
        if data.get("warnings"):
            out["warnings"] = data["warnings"]
        return out
    if cmd == "submit-worker":
        scan = data["secret_scan"]
        out = {
            "task": data["task_id"],
            "ref": data["verifier_handoff"]["candidate_output_ref"],
            "clean": scan["clean"],
        }
        if not scan["clean"]:
            out["findings"] = scan["findings"]
        return out
    if cmd == "complete-worker":
        return {
            "task": data["task_id"],
            "ref": data["verifier_handoff"]["candidate_output_ref"],
            "status": data["status"],
        }
    if cmd == "verify":
        out = {
            "task": data["task_id"],
            "verdict": data["verdict"],
            "all_verified": data["all_verified"],
        }
        scan = data.get("secret_scan")
        if scan and not scan["clean"]:
            out["secret_clean"] = False
            out["findings"] = scan["findings"]
        if data.get("dlq_entry"):
            out["dlq"] = data["dlq_entry"]["dlq_id"]
        return out
    if cmd == "finalize":
        out = {"status": data["status"], "spent": data["budget"]["total_spent"]}
        if data.get("cache_tokens_saved"):
            out["saved_tok"] = data["cache_tokens_saved"]
        return out
    return _compact_result(cmd, data)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="toa",
        description="Team of Agents (TOA) — Operations-Research Optimized Closed-Loop CLI",
    )
    parser.add_argument(
        "--state-dir",
        default=".toa",
        help="Root directory for runs, cache, artifacts, logs, and DLQ (default: .toa)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Emit full pretty-printed telemetry JSON instead of compact token-diet output",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Emit ultra-minimal JSON dropping echoed description/constraints (preserves errors, secret findings, and patch_directives)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize a new TOA run")
    p_init.add_argument("--goal", required=True)
    p_init.add_argument("--constraints", nargs="*", default=[])
    p_init.add_argument("--input-refs", nargs="*", default=[])
    p_init.add_argument("--budget", type=int, default=None)
    p_init.add_argument("--deadline-ms", type=int, default=None)
    p_init.add_argument("--run-id", default=None)
    p_init.add_argument("--policy-file", default=None)

    p_route = sub.add_parser("route", help="Decider Tier 1 cache check and routing")
    p_route.add_argument("--run-id", required=True)
    p_route.add_argument(
        "--complexity", choices=["auto", "simple", "complex"], default="auto"
    )
    p_route.add_argument("--estimated-tokens", type=int, default=1000)
    p_route.add_argument("--tasks", type=int, default=None, help="Estimated subtask count for auto-tier routing")
    p_route.add_argument("--decider-tokens", type=int, default=0)

    p_plan = sub.add_parser("plan", help="Validate and register a Planner DAG JSON")
    p_plan.add_argument("--run-id", required=True)
    p_plan.add_argument("--file", required=True)
    p_plan.add_argument("--planner-tokens", type=int, default=0)
    p_plan.add_argument("--no-subtask-cache", action="store_true")
    p_plan.add_argument("--expected-version", type=int, default=None)

    p_disp = sub.add_parser("dispatch", help="Pull next ready subtask (DBR gate)")
    p_disp.add_argument("--run-id", required=True)
    p_disp.add_argument("--task-id", default=None)
    p_disp.add_argument("--agent", default=None)
    p_disp.add_argument("--coordinator-tokens", type=int, default=0)
    p_disp.add_argument("--expected-version", type=int, default=None)

    p_aput = sub.add_parser("artifact-put", help="Store a file safely under blob://")
    p_aput.add_argument("--run-id", required=True)
    p_aput.add_argument("--uri", required=True)
    p_aput.add_argument("--file", required=True)

    p_aget = sub.add_parser("artifact-get", help="Read and verify a blob:// artifact")
    p_aget.add_argument("--run-id", required=True)
    p_aget.add_argument("--uri", required=True)

    p_cw = sub.add_parser(
        "complete-worker", help="Complete a Worker task and build Verifier handoff"
    )
    p_cw.add_argument("--run-id", required=True)
    p_cw.add_argument("--task-id", required=True)
    p_cw.add_argument("--artifact-uri", required=True)
    p_cw.add_argument("--tokens", type=int, default=None, help="Exact tokens (auto-estimated if omitted)")
    p_cw.add_argument("--evidence-refs", nargs="*", default=None)
    p_cw.add_argument("--expected-version", type=int, default=None)

    p_sw = sub.add_parser(
        "submit-worker",
        help="Single-shot artifact-put + complete-worker + secret-scan handoff",
    )
    p_sw.add_argument("--run-id", required=True)
    p_sw.add_argument("--task-id", required=True)
    p_sw.add_argument("--uri", required=True)
    p_sw.add_argument("--file", required=True)
    p_sw.add_argument("--tokens", type=int, default=None, help="Exact tokens (auto-estimated if omitted)")
    p_sw.add_argument("--evidence-refs", nargs="*", default=None)
    p_sw.add_argument("--expected-version", type=int, default=None)

    p_ver = sub.add_parser("verify", help="Apply a Verifier output JSON verdict")
    p_ver.add_argument("--run-id", required=True)
    p_ver.add_argument("--task-id", required=True)
    p_ver.add_argument("--file", required=True)
    p_ver.add_argument("--tokens", type=int, default=None, help="Exact tokens (auto-estimated if omitted)")
    p_ver.add_argument("--no-strict-secrets", action="store_true")
    p_ver.add_argument("--no-subtask-cache", action="store_true")
    p_ver.add_argument("--expected-version", type=int, default=None)

    p_fail = sub.add_parser("fail", help="Record structured error frame & triage")
    p_fail.add_argument("--run-id", required=True)
    p_fail.add_argument("--task-id", required=True)
    p_fail.add_argument("--agent", required=True)
    p_fail.add_argument("--file", required=True)
    p_fail.add_argument("--expected-version", type=int, default=None)

    p_fin = sub.add_parser("finalize", help="Decider sign-off and Tier 1 cache store")
    p_fin.add_argument("--run-id", required=True)
    p_fin.add_argument("--decider-tokens", type=int, default=0)
    p_fin.add_argument("--no-cache", action="store_true")
    p_fin.add_argument("--expected-version", type=int, default=None)

    p_rep = sub.add_parser("report", help="Generate offline self-contained HTML run summary")
    p_rep.add_argument("--run-id", required=True)
    p_rep.add_argument("--out", default=None, help="Output HTML path (default: <run_dir>/report.html)")

    p_stat = sub.add_parser("status", help="Inspect run health, OR metrics, and ledger")
    p_stat.add_argument("--run-id", required=True)
    p_stat.add_argument("--ca", type=float, default=None)
    p_stat.add_argument("--cs", type=float, default=None)
    p_stat.add_argument("--service-ms", type=float, default=None)

    p_dlq = sub.add_parser("dlq", help="List Dead-Letter Queue entries for a run")
    p_dlq.add_argument("--run-id", required=True)

    p_hb = sub.add_parser("heartbeat", help="Append an agent.heartbeat event")
    p_hb.add_argument("--run-id", required=True)
    p_hb.add_argument("--agent", required=True)
    p_hb.add_argument("--note", default="alive")

    p_val = sub.add_parser("validate", help="Validate a JSON file against a TOA schema")
    p_val.add_argument("--schema", choices=sorted(SCHEMA_FILES), required=True)
    p_val.add_argument("--file", required=True)

    p_scan = sub.add_parser("scan-secrets", help="Scan a file or blob:// URI for secrets")
    p_scan.add_argument("--file", default=None)
    p_scan.add_argument("--run-id", default=None)
    p_scan.add_argument("--uri", default=None)

    p_red = sub.add_parser("redact", help="Mask likely secrets in a file safely")
    p_red.add_argument("--file", required=True)
    p_red.add_argument("--out", default=None, help="Output file path (prints redacted text to stdout if omitted)")

    p_run = sub.add_parser("run", help="One-command closed-loop TOA runner (mock, gemini, openai, anthropic)")
    p_run.add_argument("--goal", required=True)
    p_run.add_argument("--provider", choices=["mock", "gemini", "openai", "anthropic"], default="mock")
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--constraints", nargs="*", default=[])
    p_run.add_argument("--context", default=None, help="Inline context text")
    p_run.add_argument("--input-files", nargs="*", default=[], help="Local input file paths (fingerprinted for cache)")
    p_run.add_argument("--budget", type=int, default=20000)
    p_run.add_argument("--complexity", choices=["auto", "simple", "complex"], default="auto")
    p_run.add_argument("--tasks", type=int, default=1, help="Estimated subtask count for auto-tier routing")
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--report", default=None, help="Optional path to write offline HTML dashboard")
    p_run.add_argument("--no-subtask-cache", action="store_true")

    p_res = sub.add_parser("resume", help="Resume an interrupted TOA run without re-running verified tasks")
    p_res.add_argument("--run-id", required=True)
    p_res.add_argument("--provider", choices=["mock", "gemini", "openai", "anthropic"], default=None)
    p_res.add_argument("--model", default=None)
    p_res.add_argument("--report", default=None, help="Optional path to write offline HTML dashboard")
    p_res.add_argument("--no-subtask-cache", action="store_true")

    p_cget = sub.add_parser("cache-get", help="Check Tier 1 cache directly")
    p_cget.add_argument("--goal", required=True)
    p_cget.add_argument("--constraints", nargs="*", default=[])
    p_cget.add_argument("--input-refs", nargs="*", default=[])

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_root = Path(args.state_dir)

    try:
        cmd = args.command
        verbose = bool(args.verbose)
        quiet = bool(args.quiet) and not verbose
        emit = lambda payload: _print_json(  # noqa: E731
            payload if verbose else (_quiet_result(cmd, payload) if quiet else _compact_result(cmd, payload)),
            verbose=verbose,
        )
        if cmd == "init":
            overrides = _read_json_arg(args.policy_file) if args.policy_file else None
            emit(
                init_run(
                    state_root,
                    goal=args.goal,
                    constraints=args.constraints,
                    input_refs=args.input_refs,
                    budget=args.budget,
                    deadline_ms=args.deadline_ms,
                    policy_overrides=overrides,
                    correlation_id=args.run_id,
                )
            )
        elif cmd == "route":
            emit(
                route_run(
                    state_root,
                    args.run_id,
                    complexity=args.complexity,
                    estimated_tokens=args.estimated_tokens,
                    task_count=args.tasks,
                    decider_tokens=args.decider_tokens,
                )
            )
        elif cmd == "plan":
            emit(
                register_plan(
                    state_root,
                    args.run_id,
                    _read_json_arg(args.file),
                    planner_tokens=args.planner_tokens,
                    use_subtask_cache=not args.no_subtask_cache,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "dispatch":
            emit(
                dispatch_next(
                    state_root,
                    args.run_id,
                    task_id=args.task_id,
                    agent_id=args.agent,
                    coordinator_tokens=args.coordinator_tokens,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "artifact-put":
            store = RunStore(state_root, args.run_id)
            data = Path(args.file).read_bytes()
            emit(store.artifacts.put_bytes(args.uri, data))
        elif cmd == "artifact-get":
            store = RunStore(state_root, args.run_id)
            text = store.artifacts.get_text(args.uri, verify_integrity=True)
            _print_json({"uri": args.uri, "content": text}, verbose=verbose)
        elif cmd == "complete-worker":
            emit(
                complete_worker(
                    state_root,
                    args.run_id,
                    task_id=args.task_id,
                    artifact_uri=args.artifact_uri,
                    tokens=args.tokens,
                    evidence_refs=args.evidence_refs,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "submit-worker":
            emit(
                submit_worker(
                    state_root,
                    args.run_id,
                    task_id=args.task_id,
                    artifact_uri=args.uri,
                    file_path=Path(args.file),
                    tokens=args.tokens,
                    evidence_refs=args.evidence_refs,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "verify":
            emit(
                apply_verdict(
                    state_root,
                    args.run_id,
                    task_id=args.task_id,
                    verdict_obj=_read_json_arg(args.file),
                    tokens=args.tokens,
                    strict_secrets=not args.no_strict_secrets,
                    cache_subtasks=not args.no_subtask_cache,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "fail":
            emit(
                record_failure(
                    state_root,
                    args.run_id,
                    task_id=args.task_id,
                    agent_id=args.agent,
                    error_frame=_read_json_arg(args.file),
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "finalize":
            emit(
                finalize_run(
                    state_root,
                    args.run_id,
                    decider_tokens=args.decider_tokens,
                    cache_result=not args.no_cache,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "report":
            emit(
                write_run_report(
                    state_root,
                    args.run_id,
                    Path(args.out) if args.out else None,
                )
            )
        elif cmd == "status":
            _print_json(
                get_status(
                    state_root,
                    args.run_id,
                    ca=args.ca,
                    cs=args.cs,
                    mean_service_time_ms=args.service_ms,
                ),
                verbose=verbose,
            )
        elif cmd == "dlq":
            store = RunStore(state_root, args.run_id)
            _print_json(
                {"correlation_id": args.run_id, "entries": read_jsonl(store.dlq_path)},
                verbose=verbose,
            )
        elif cmd == "heartbeat":
            emit(log_heartbeat(state_root, args.run_id, args.agent, args.note))
        elif cmd == "validate":
            errors = validate_instance(args.schema, _read_json_arg(args.file))
            _print_json(
                {"schema": args.schema, "valid": len(errors) == 0, "errors": errors},
                verbose=verbose,
            )
            return 0 if not errors else 2
        elif cmd == "scan-secrets":
            if args.uri and args.run_id:
                text = RunStore(state_root, args.run_id).artifacts.get_text(args.uri)
            elif args.file:
                text = Path(args.file).read_text(encoding="utf-8")
            else:
                parser.error("scan-secrets requires either --file or (--run-id and --uri)")
            report = scan_text(text)
            _print_json(report, verbose=verbose)
            return 0 if report["clean"] else 2
        elif cmd == "redact":
            raw = Path(args.file).read_text(encoding="utf-8")
            cleaned, count = redact_text(raw)
            if args.out:
                out_path = Path(args.out)
                out_path.write_text(cleaned, encoding="utf-8")
                _print_json({"ok": True, "out": str(out_path), "redacted_count": count}, verbose=verbose)
            else:
                print(cleaned, end="" if cleaned.endswith("\n") else "\n")
        elif cmd == "run":
            emit(
                execute_run(
                    state_root,
                    goal=args.goal,
                    provider=args.provider,
                    model=args.model,
                    constraints=args.constraints,
                    context_text=args.context,
                    input_files=args.input_files,
                    budget=args.budget,
                    complexity=args.complexity,
                    task_count=args.tasks,
                    run_id=args.run_id,
                    report_path=Path(args.report) if args.report else None,
                    use_subtask_cache=not args.no_subtask_cache,
                )
            )
        elif cmd == "resume":
            emit(
                resume_run(
                    state_root,
                    args.run_id,
                    provider=args.provider,
                    model=args.model,
                    report_path=Path(args.report) if args.report else None,
                    use_subtask_cache=(False if args.no_subtask_cache else None),
                )
            )
        elif cmd == "cache-get":
            hit = Tier1Cache(state_root).get(args.goal, args.constraints, args.input_refs)
            _print_json({"hit": hit is not None, "entry": hit}, verbose=verbose)
        return 0
    except SchemaValidationError as exc:
        print(
            json.dumps(
                {
                    "code": "SCHEMA_INVALID",
                    "severity": "medium",
                    "retryable": False,
                    "retry_after_ms": 0,
                    "remediation": "escalate",
                    "message": str(exc),
                }
            ),
            file=sys.stderr,
        )
        return 2
    except VersionConflictError as exc:
        print(
            json.dumps(
                {
                    "code": "CONFLICT",
                    "severity": "medium",
                    "retryable": True,
                    "retry_after_ms": 200,
                    "remediation": "retry",
                    "message": str(exc),
                }
            ),
            file=sys.stderr,
        )
        return 3
    except UnsafeArtifactURIError as exc:
        print(
            json.dumps(
                {
                    "code": "PERMISSION_DENIED",
                    "severity": "high",
                    "retryable": False,
                    "retry_after_ms": 0,
                    "remediation": "escalate",
                    "message": str(exc),
                }
            ),
            file=sys.stderr,
        )
        return 4
    except Exception as exc:  # pragma: no cover - top-level CLI boundary
        print(
            json.dumps(
                {
                    "code": "TOOL_FAILURE",
                    "severity": "high",
                    "retryable": False,
                    "retry_after_ms": 0,
                    "remediation": "escalate",
                    "message": str(exc),
                }
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
