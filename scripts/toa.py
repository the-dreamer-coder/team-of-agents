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

from scripts.hygiene import scan_text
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


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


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
    p_route.add_argument("--decider-tokens", type=int, default=0)

    p_plan = sub.add_parser("plan", help="Validate and register a Planner DAG JSON")
    p_plan.add_argument("--run-id", required=True)
    p_plan.add_argument("--file", required=True)
    p_plan.add_argument("--planner-tokens", type=int, default=0)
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
    p_cw.add_argument("--tokens", type=int, default=0)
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
    p_sw.add_argument("--tokens", type=int, default=0)
    p_sw.add_argument("--evidence-refs", nargs="*", default=None)
    p_sw.add_argument("--expected-version", type=int, default=None)

    p_ver = sub.add_parser("verify", help="Apply a Verifier output JSON verdict")
    p_ver.add_argument("--run-id", required=True)
    p_ver.add_argument("--task-id", required=True)
    p_ver.add_argument("--file", required=True)
    p_ver.add_argument("--tokens", type=int, default=0)
    p_ver.add_argument("--no-strict-secrets", action="store_true")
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
        if cmd == "init":
            overrides = _read_json_arg(args.policy_file) if args.policy_file else None
            _print_json(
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
            _print_json(
                route_run(
                    state_root,
                    args.run_id,
                    complexity=args.complexity,
                    estimated_tokens=args.estimated_tokens,
                    decider_tokens=args.decider_tokens,
                )
            )
        elif cmd == "plan":
            _print_json(
                register_plan(
                    state_root,
                    args.run_id,
                    _read_json_arg(args.file),
                    planner_tokens=args.planner_tokens,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "dispatch":
            _print_json(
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
            _print_json(store.artifacts.put_bytes(args.uri, data))
        elif cmd == "artifact-get":
            store = RunStore(state_root, args.run_id)
            text = store.artifacts.get_text(args.uri, verify_integrity=True)
            _print_json({"uri": args.uri, "content": text})
        elif cmd == "complete-worker":
            _print_json(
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
            _print_json(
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
            _print_json(
                apply_verdict(
                    state_root,
                    args.run_id,
                    task_id=args.task_id,
                    verdict_obj=_read_json_arg(args.file),
                    tokens=args.tokens,
                    strict_secrets=not args.no_strict_secrets,
                    expected_version=args.expected_version,
                )
            )
        elif cmd == "fail":
            _print_json(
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
            _print_json(
                finalize_run(
                    state_root,
                    args.run_id,
                    decider_tokens=args.decider_tokens,
                    cache_result=not args.no_cache,
                    expected_version=args.expected_version,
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
                )
            )
        elif cmd == "dlq":
            store = RunStore(state_root, args.run_id)
            _print_json({"correlation_id": args.run_id, "entries": read_jsonl(store.dlq_path)})
        elif cmd == "heartbeat":
            _print_json(log_heartbeat(state_root, args.run_id, args.agent, args.note))
        elif cmd == "validate":
            errors = validate_instance(args.schema, _read_json_arg(args.file))
            _print_json({"schema": args.schema, "valid": len(errors) == 0, "errors": errors})
            return 0 if not errors else 2
        elif cmd == "scan-secrets":
            if args.uri and args.run_id:
                text = RunStore(state_root, args.run_id).artifacts.get_text(args.uri)
            elif args.file:
                text = Path(args.file).read_text(encoding="utf-8")
            else:
                parser.error("scan-secrets requires either --file or (--run-id and --uri)")
            report = scan_text(text)
            _print_json(report)
            return 0 if report["clean"] else 2
        elif cmd == "cache-get":
            hit = Tier1Cache(state_root).get(args.goal, args.constraints, args.input_refs)
            _print_json({"hit": hit is not None, "entry": hit})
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
