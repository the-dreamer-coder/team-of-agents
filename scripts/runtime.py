"""End-to-end closed-loop TOA orchestration runtime."""

from __future__ import annotations

import json
import math
import random
import uuid
from pathlib import Path
from typing import Any

from .fault_tolerance import (
    decide_failure_action,
    get_breaker_state,
    is_agent_available,
    record_agent_failure,
    record_agent_success,
)
from .hygiene import scan_text
from .or_engine import (
    compute_budget_summary,
    compute_queue_metrics,
    compute_two_lane_metrics,
    evaluate_admission,
)
from .pricing import summarize_run_cost
from .schemas import assert_valid
from .storage import (
    ArtifactIntegrityError,
    RunStore,
    Tier1Cache,
    fingerprint_inputs,
    now_ms,
    read_jsonl,
    sha256_bytes,
    utc_now_iso,
    validate_safe_id,
)

DEFAULTS_PATH = Path(__file__).resolve().parent.parent / "references" / "defaults.json"
ACTIVE_STATUSES = frozenset({"in_progress", "awaiting_verification"})


def load_defaults() -> dict[str, Any]:
    with DEFAULTS_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _new_correlation_id() -> str:
    return f"run_{uuid.uuid4().hex[:10]}"


def estimate_tokens_from_text(text: str) -> int:
    """Estimate token count using chars/4 heuristic (clearly marked as estimated)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def _add_spend(
    state: dict[str, Any],
    role: str,
    tokens: int,
    *,
    source: str = "exact",
) -> None:
    if tokens < 0:
        raise ValueError("tokens must be non-negative")
    spend = state.setdefault("spend_by_role", {})
    spend[role] = int(spend.get(role, 0)) + int(tokens)
    if tokens > 0:
        sources = state.setdefault("spend_sources", {"exact": 0, "estimated": 0})
        sources[source] = int(sources.get(source, 0)) + int(tokens)


def _topo_order(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return acyclic tasks ordered so every dependency precedes its dependents."""
    by_id = {t["task_id"]: t for t in tasks}
    order: list[dict[str, Any]] = []
    seen: set[str] = set()

    def visit(tid: str) -> None:
        if tid in seen:
            return
        for dep in by_id[tid].get("depends_on", []):
            visit(dep)
        seen.add(tid)
        order.append(by_id[tid])

    for task in tasks:
        visit(task["task_id"])
    return order


def _task_lane(task: dict[str, Any]) -> str:
    explicit = task.get("lane")
    if explicit in ("independent", "shared"):
        return explicit
    if task.get("shared_resources") or task.get("depends_on"):
        return "shared"
    return "independent"


def _lane_wip_counts(state: dict[str, Any]) -> tuple[int, int, int]:
    """Return (independent_in_progress, shared_in_progress, awaiting_verification)."""
    independent_wip = 0
    shared_wip = 0
    awaiting_qa = 0
    for task in state.get("tasks", {}).values():
        status = task.get("status")
        if status == "awaiting_verification":
            awaiting_qa += 1
        elif status == "in_progress":
            if _task_lane(task) == "independent":
                independent_wip += 1
            else:
                shared_wip += 1
    return independent_wip, shared_wip, awaiting_qa


def _active_shared_resources(
    state: dict[str, Any], *, exclude_task_id: str | None = None
) -> set[str]:
    locked: set[str] = set()
    for tid, task in state.get("tasks", {}).items():
        if exclude_task_id and tid == exclude_task_id:
            continue
        status = task.get("status")
        pending_rework = status == "ready" and int(task.get("revisions", 0)) > 0
        if status in ACTIVE_STATUSES or pending_rework:
            locked.update(task.get("shared_resources", []))
    return locked


def _active_wip(state: dict[str, Any]) -> int:
    return sum(
        1 for task in state.get("tasks", {}).values() if task["status"] in ACTIVE_STATUSES
    )


def _detect_cycle(tasks: list[dict[str, Any]]) -> list[str] | None:
    """Return a cycle path if the task dependency graph is cyclic, else None."""
    ids = {t["task_id"] for t in tasks}
    graph: dict[str, list[str]] = {}
    for task in tasks:
        for dep in task["depends_on"]:
            if dep not in ids:
                raise ValueError(
                    f"Task '{task['task_id']}' depends on unknown task '{dep}'"
                )
        graph[task["task_id"]] = list(task["depends_on"])

    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str, trail: list[str]) -> list[str] | None:
        visiting.add(node)
        trail.append(node)
        for nxt in graph.get(node, []):
            if nxt in visiting:
                start = trail.index(nxt)
                return trail[start:] + [nxt]
            if nxt not in visited:
                found = dfs(nxt, trail)
                if found:
                    return found
        trail.pop()
        visiting.remove(node)
        visited.add(node)
        return None

    for tid in graph:
        if tid not in visited:
            cycle = dfs(tid, [])
            if cycle:
                return cycle
    return None


def _priority_rank(priority: str) -> int:
    return {"high": 0, "normal": 1, "low": 2}.get(priority, 1)


def _assert_uri_unclaimed(state: dict[str, Any], task_id: str, uri: str) -> None:
    for other_id, other in state.get("tasks", {}).items():
        if other_id != task_id and other.get("artifact_uri") == uri:
            raise ValueError(f"Artifact URI {uri!r} already belongs to task '{other_id}'")


def _restore_cached_artifacts(state_root: Path, store: RunStore, entry: dict[str, Any]) -> bool:
    """Copy a cached delivery's artifacts into this run. False means treat as a miss."""
    result = entry.get("result")
    source_id = entry.get("source_run_id")
    if not source_id or not isinstance(result, dict) or not result.get("artifacts"):
        return True
    source = RunStore(state_root, source_id)
    hashes = result.get("artifact_sha256", {})
    copies = []
    try:
        for tid, uri in result["artifacts"].items():
            data = source.artifacts.get_bytes(uri, verify_integrity=True)
            if hashes.get(tid) and sha256_bytes(data) != hashes[tid]:
                return False
            copies.append((uri, data))
    except (FileNotFoundError, ArtifactIntegrityError):
        return False
    for uri, data in copies:
        store.artifacts.put_bytes(uri, data)
    return True


def init_run(
    state_root: Path,
    *,
    goal: str,
    constraints: list[str] | None = None,
    input_refs: list[str] | None = None,
    budget: int | None = None,
    deadline_ms: int | None = None,
    policy_overrides: dict[str, Any] | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Initialize a new TOA run with shared budget, deadline, and policy."""
    defaults = load_defaults()
    policy = dict(defaults)
    if policy_overrides:
        policy.update(policy_overrides)

    run_id = validate_safe_id(correlation_id or _new_correlation_id(), "correlation_id")
    store = RunStore(state_root, run_id)
    if store.exists():
        raise FileExistsError(f"Run '{run_id}' already exists")

    total_budget = int(
        budget if budget is not None else policy["default_total_budget_tokens"]
    )
    global_deadline = int(
        deadline_ms if deadline_ms is not None else policy["default_deadline_ms"]
    )
    created_ms = now_ms()

    state: dict[str, Any] = {
        "protocol_version": policy["protocol_version"],
        "correlation_id": run_id,
        "version": 0,
        "status": "initialized",
        "tier": None,
        "goal": goal,
        "constraints": list(constraints or []),
        "input_refs": list(input_refs or []),
        "total_budget": total_budget,
        "deadline_ms": global_deadline,
        "created_at": utc_now_iso(),
        "created_at_ms": created_ms,
        "deadline_at_ms": created_ms + global_deadline,
        "policy": policy,
        "spend_by_role": {
            "decider": 0,
            "planner": 0,
            "coordinator": 0,
            "worker": 0,
            "verifier": 0,
        },
        "plan_id": None,
        "tasks": {},
        "verified_buffer": {},
        "circuit_breakers": {},
        "last_message_id": None,
        "final_delivery": None,
    }

    store.save_state(state)
    msg = store.append_message(
        sender="user",
        recipient="decider",
        msg_type="command",
        payload={
            "goal": goal,
            "constraints": state["constraints"],
            "input_refs": state["input_refs"],
            "budget": total_budget,
            "deadline_ms": global_deadline,
        },
        idempotency_key=f"{run_id}_submit",
        expected_version=0,
        causation_id=None,
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=0)

    return {
        "correlation_id": run_id,
        "run_dir": str(store.run_dir),
        "version": state["version"],
        "status": state["status"],
        "budget": compute_budget_summary(
            total_budget, state["spend_by_role"], policy
        ),
        "initial_message_id": msg["message_id"],
    }


def route_run(
    state_root: Path,
    correlation_id: str,
    *,
    complexity: str = "auto",
    estimated_tokens: int = 1000,
    task_count: int | None = None,
    decider_tokens: int = 0,
    current_time_ms: int | None = None,
) -> dict[str, Any]:
    """Decider routing: Tier 1 Cache -> Tier 2 Simple -> Tier 3 Complex."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    expected = state["version"]
    store.assert_version(expected)
    policy = state["policy"]

    # Tier 1: exact canonical SHA-256 cache check with file-change validation
    current_fps = fingerprint_inputs(state.get("input_refs", []), artifact_store=store.artifacts)
    cached = store.cache.get(
        state["goal"],
        state["constraints"],
        state["input_refs"],
        input_fingerprints=current_fps,
        current_time_ms=current_time_ms,
    )
    if cached is not None and _restore_cached_artifacts(state_root, store, cached):
        state["tier"] = "TIER_1_CACHE"
        state["status"] = "completed_from_cache"
        state["final_delivery"] = {
            "delivered_at": utc_now_iso(),
            "source": "tier_1_cache",
            "cache_key": cached["cache_key"],
            "result": cached["result"],
        }
        msg = store.append_message(
            sender="decider",
            recipient="user",
            msg_type="artifact",
            payload={
                "tier": "TIER_1_CACHE",
                "cache_key": cached["cache_key"],
                "llm_calls": 0,
            },
            idempotency_key=f"{correlation_id}_cache_hit",
            expected_version=expected,
            causation_id=state["last_message_id"],
            ttl_ms=int(policy["default_ttl_ms"]),
        )
        state["last_message_id"] = msg["message_id"]
        store.save_state(state, expected_version=expected)
        return {
            "correlation_id": correlation_id,
            "tier": "TIER_1_CACHE",
            "llm_calls": 0,
            "cache_key": cached["cache_key"],
            "cached_result": cached["result"],
            "next_role": "user",
        }

    # Cache miss -> check admission budget/WIP
    admission = evaluate_admission(
        active_wip=_active_wip(state),
        total_budget=state["total_budget"],
        spend_by_role=state["spend_by_role"],
        estimated_tokens=estimated_tokens + decider_tokens,
        role="decider",
        policy=policy,
        check_wip=True,
    )
    if not admission["allowed"]:
        return {
            "correlation_id": correlation_id,
            "tier": "REJECTED_ADMISSION",
            "admitted": False,
            "reasons": admission["reasons"],
            "admission": admission,
        }

    _add_spend(state, "decider", decider_tokens)

    if complexity == "simple":
        tier = "TIER_2_SIMPLE"
        next_role = "coordinator"
    elif complexity == "complex":
        tier = "TIER_3_COMPLEX"
        next_role = "planner"
    else:
        # Auto heuristic: skip Planner on small 1-4 task runs to save startup overhead
        max_t2_tasks = int(policy.get("tier2_max_subtasks", 4))
        max_t2_tokens = int(policy.get("tier2_max_estimated_tokens", 6000))
        is_simple = (
            estimated_tokens <= max_t2_tokens
            and (task_count is None or task_count <= max_t2_tasks)
            and len(state["constraints"]) <= 4
            and len(state["goal"].split()) <= 50
        )
        tier = "TIER_2_SIMPLE" if is_simple else "TIER_3_COMPLEX"
        next_role = "coordinator" if is_simple else "planner"

    state["tier"] = tier
    state["input_fingerprints"] = current_fps
    state["status"] = "routed"
    msg = store.append_message(
        sender="decider",
        recipient=next_role,
        msg_type="command",
        payload={
            "tier": tier,
            "goal": state["goal"],
            "constraints": state["constraints"],
            "input_refs": state["input_refs"],
            "remaining_execution_budget": admission["budget"][
                "remaining_execution_budget"
            ],
        },
        idempotency_key=f"{correlation_id}_route_{tier}",
        expected_version=expected,
        causation_id=state["last_message_id"],
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=expected)

    return {
        "correlation_id": correlation_id,
        "tier": tier,
        "admitted": True,
        "next_role": next_role,
        "message_id": msg["message_id"],
        "admission": admission,
    }


def register_plan(
    state_root: Path,
    correlation_id: str,
    plan: dict[str, Any],
    *,
    planner_tokens: int = 0,
    use_subtask_cache: bool = True,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Validate and register a Planner DAG (or lean Tier 2 plan), reusing cached subtasks."""
    assert_valid("plan", plan)

    seen_ids: set[str] = set()
    for task in plan["tasks"]:
        tid = task["task_id"]
        if tid in seen_ids:
            raise ValueError(f"Duplicate task_id in plan: '{tid}'")
        seen_ids.add(tid)

    cycle = _detect_cycle(plan["tasks"])
    if cycle:
        raise ValueError(f"Cyclic dependency detected in plan: {' -> '.join(cycle)}")

    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    ver = expected_version if expected_version is not None else state["version"]
    store.assert_version(ver)
    policy = state["policy"]

    if int(plan["token_budget"]) > int(state["total_budget"]):
        raise ValueError(
            f"Plan token_budget ({plan['token_budget']}) exceeds run budget ({state['total_budget']})"
        )

    _add_spend(state, "planner", planner_tokens)
    budget = compute_budget_summary(state["total_budget"], state["spend_by_role"], policy)

    estimated_total = sum(int(t["estimated_tokens"]) for t in plan["tasks"])
    if estimated_total > budget["remaining_execution_budget"]:
        raise ValueError(
            f"Plan estimated worker tokens ({estimated_total}) exceed remaining "
            f"execution budget after QA reserve ({budget['remaining_execution_budget']})"
        )

    state["plan_id"] = plan["plan_id"]
    state["status"] = "planned"
    tasks_map: dict[str, dict[str, Any]] = {}
    verified_buffer = state.setdefault("verified_buffer", {})
    cached_tasks: list[str] = []
    tokens_saved_total = int(state.get("cache_tokens_saved", 0))
    verified_hashes: dict[str, str] = {}

    for spec in _topo_order(plan["tasks"]):
        tid = spec["task_id"]
        in_refs = list(spec.get("input_refs", []))
        ev_refs = list(spec.get("evidence_refs", []))
        in_fps = fingerprint_inputs(in_refs, artifact_store=store.artifacts)
        dep_hashes = {
            dep: verified_hashes[dep]
            for dep in spec["depends_on"]
            if dep in verified_hashes
        }
        all_deps_cached = all(dep in verified_hashes for dep in spec["depends_on"])

        t_entry: dict[str, Any] = {
            "task_id": tid,
            "description": spec["description"],
            "depends_on": list(spec["depends_on"]),
            "constraints": list(spec["constraints"]),
            "allowed_tools": list(spec["allowed_tools"]),
            "input_refs": in_refs,
            "evidence_refs": ev_refs,
            "input_fingerprints": in_fps,
            "dep_hashes": dep_hashes,
            "estimated_tokens": int(spec["estimated_tokens"]),
            "priority": spec.get("priority", "normal"),
            "worker_role": spec.get("worker_role", f"worker_{tid}"),
            "lane": _task_lane(spec),
            "shared_resources": list(dict.fromkeys(spec.get("shared_resources", []))),
            "status": "ready",
            "attempts": 0,
            "revisions": 0,
            "assigned_agent": None,
            "artifact_uri": None,
            "patch_directives": [],
            "last_verdict": None,
            "last_message_id": None,
            "cached_hit": False,
            "tokens_saved": 0,
            "secret_clean": None,
        }

        if use_subtask_cache and all_deps_cached:
            hit = store.subtask_cache.get(
                spec["description"],
                constraints=spec["constraints"],
                input_refs=in_refs,
                evidence_refs=ev_refs,
                input_fingerprints=in_fps,
                dep_hashes=dep_hashes,
            )
            if hit is not None:
                meta, blob_bytes = hit
                suffix = meta.get("artifact_suffix") or ".out"
                cached_uri = f"blob://outputs/{tid}_cached{suffix}"
                store.artifacts.put_bytes(cached_uri, blob_bytes)
                saved = int(meta.get("estimated_tokens_saved") or spec["estimated_tokens"])
                t_entry["status"] = "verified"
                t_entry["artifact_uri"] = cached_uri
                t_entry["cached_hit"] = True
                t_entry["tokens_saved"] = saved
                t_entry["secret_clean"] = True
                t_entry["last_verdict"] = {
                    "verdict": "PASS",
                    "score": float(meta.get("score", 1.0)),
                    "failed_checks": [],
                    "patch_directives": [],
                }
                verified_buffer[tid] = {
                    "task_id": tid,
                    "artifact_uri": cached_uri,
                    "artifact_sha256": meta["sha256"],
                    "evidence_refs": ev_refs,
                    "score": float(meta.get("score", 1.0)),
                    "cached_hit": True,
                    "tokens_saved": saved,
                    "verified_at": utc_now_iso(),
                }
                verified_hashes[tid] = meta["sha256"]
                cached_tasks.append(tid)
                tokens_saved_total += saved

        tasks_map[tid] = t_entry

    state["tasks"] = tasks_map
    state["cache_tokens_saved"] = tokens_saved_total
    if tasks_map and all(t["status"] == "verified" for t in tasks_map.values()):
        state["status"] = "ready_to_finalize"

    msg = store.append_message(
        sender="planner",
        recipient="coordinator",
        msg_type="command",
        payload={
            "plan_id": plan["plan_id"],
            "task_count": len(tasks_map),
            "cached_tasks": cached_tasks,
            "estimated_worker_tokens": estimated_total,
        },
        idempotency_key=f"{correlation_id}_plan_{plan['plan_id']}",
        expected_version=ver,
        causation_id=state["last_message_id"],
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=ver)

    for tid, tstate in tasks_map.items():
        store.append_event(
            "task.created",
            "planner",
            {
                "depends_on": tstate["depends_on"],
                "estimated_tokens": tstate["estimated_tokens"],
                "lane": tstate["lane"],
                "shared_resources": tstate["shared_resources"],
                "cached_hit": tstate["cached_hit"],
            },
            task_id=tid,
            causation_id=msg["message_id"],
        )
        if tstate["cached_hit"]:
            store.append_event(
                "task.completed",
                "subtask_cache",
                {
                    "artifact_uri": tstate["artifact_uri"],
                    "cache_hit": True,
                    "tokens_saved": tstate["tokens_saved"],
                },
                task_id=tid,
                causation_id=msg["message_id"],
            )

    return {
        "correlation_id": correlation_id,
        "plan_id": plan["plan_id"],
        "task_count": len(tasks_map),
        "cached_tasks": cached_tasks,
        "cache_tokens_saved": tokens_saved_total,
        "estimated_worker_tokens": estimated_total,
        "budget": budget,
        "message_id": msg["message_id"],
    }


def dispatch_next(
    state_root: Path,
    correlation_id: str,
    *,
    task_id: str | None = None,
    agent_id: str | None = None,
    coordinator_tokens: int = 0,
    current_time_ms: int | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Coordinator adaptive two-lane DBR pull-gate: dispatch one ready subtask."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    ver = expected_version if expected_version is not None else state["version"]
    store.assert_version(ver)
    policy = state["policy"]
    ts_ms = current_time_ms if current_time_ms is not None else now_ms()
    verified = set(state.get("verified_buffer", {}).keys())

    candidates: list[dict[str, Any]] = []
    for t in state.get("tasks", {}).values():
        if task_id and t["task_id"] != task_id:
            continue
        if t["status"] != "ready":
            continue
        if all(dep in verified for dep in t["depends_on"]):
            candidates.append(t)

    if not candidates:
        return {
            "correlation_id": correlation_id,
            "dispatched": False,
            "reason": "No ready tasks with satisfied dependencies",
            "active_wip": _active_wip(state),
        }

    candidates.sort(
        key=lambda item: (
            0 if int(item.get("revisions", 0)) > 0 else 1,
            _priority_rank(item["priority"]),
            item["task_id"],
        )
    )
    ind_wip, sh_wip, awaiting_qa = _lane_wip_counts(state)
    qa_buffer_max = int(policy.get("qa_buffer_max", 6))
    if awaiting_qa >= qa_buffer_max:
        return {
            "correlation_id": correlation_id,
            "dispatched": False,
            "reason": (
                f"QA buffer full ({awaiting_qa}/{qa_buffer_max}); "
                "verify waiting outputs before pulling more work"
            ),
            "awaiting_qa": awaiting_qa,
            "qa_buffer_max": qa_buffer_max,
        }

    chosen: dict[str, Any] | None = None
    target_agent = ""
    admission: dict[str, Any] | None = None
    chosen_lane = "shared"
    first_block: dict[str, Any] | None = None

    for cand in candidates:
        cand_agent = agent_id or cand["worker_role"]
        cand_lane = _task_lane(cand)
        cand_resources = set(cand.get("shared_resources", []))

        if not is_agent_available(state.get("circuit_breakers", {}), cand_agent, ts_ms):
            breaker = get_breaker_state(state.get("circuit_breakers", {}), cand_agent, ts_ms)
            if first_block is None:
                first_block = {
                    "correlation_id": correlation_id,
                    "dispatched": False,
                    "reason": f"Circuit breaker OPEN for agent '{cand_agent}'",
                    "task_id": cand["task_id"],
                    "lane": cand_lane,
                    "circuit_breaker": breaker,
                }
            continue

        locked_resources = _active_shared_resources(state, exclude_task_id=cand["task_id"])
        conflict = sorted(cand_resources & locked_resources)
        if conflict:
            if first_block is None:
                first_block = {
                    "correlation_id": correlation_id,
                    "dispatched": False,
                    "reason": f"Shared resource conflict on {', '.join(conflict)}",
                    "task_id": cand["task_id"],
                    "lane": cand_lane,
                    "conflicting_resources": conflict,
                }
            continue

        cand_admission = evaluate_admission(
            active_wip=_active_wip(state),
            total_budget=state["total_budget"],
            spend_by_role=state["spend_by_role"],
            estimated_tokens=cand["estimated_tokens"] + coordinator_tokens,
            role="worker",
            policy=policy,
            priority=cand["priority"],
            check_wip=True,
            lane=cand_lane,
            independent_wip=ind_wip,
            shared_wip=sh_wip,
            awaiting_qa=awaiting_qa,
        )
        if not cand_admission["allowed"]:
            if first_block is None:
                first_block = {
                    "correlation_id": correlation_id,
                    "dispatched": False,
                    "reason": "; ".join(cand_admission["reasons"]),
                    "task_id": cand["task_id"],
                    "lane": cand_lane,
                    "admission": cand_admission,
                }
            continue

        chosen = cand
        target_agent = cand_agent
        chosen_lane = cand_lane
        admission = cand_admission
        break

    if chosen is None or admission is None:
        return first_block or {
            "correlation_id": correlation_id,
            "dispatched": False,
            "reason": "No admissible ready tasks",
            "active_wip": _active_wip(state),
        }

    _add_spend(state, "coordinator", coordinator_tokens)
    chosen["attempts"] += 1
    chosen["status"] = "in_progress"
    chosen["assigned_agent"] = target_agent
    chosen["lane"] = chosen_lane
    state["status"] = "running"

    # Pull upstream verified artifact URIs as explicit input references (no chatter!)
    upstream_refs = [
        state["verified_buffer"][dep]["artifact_uri"]
        for dep in chosen["depends_on"]
        if dep in state["verified_buffer"]
    ]
    worker_brief = {
        "task_id": chosen["task_id"],
        "description": chosen["description"],
        "depends_on": list(chosen.get("depends_on", [])),
        "constraints": chosen["constraints"],
        "allowed_tools": chosen["allowed_tools"],
        "input_refs": list(dict.fromkeys(chosen["input_refs"] + upstream_refs)),
        "evidence_refs": chosen["evidence_refs"],
        "patch_directives": chosen["patch_directives"],
        "attempt": chosen["attempts"],
        "lane": chosen_lane,
        "shared_resources": list(chosen.get("shared_resources", [])),
    }

    msg = store.append_message(
        sender="coordinator",
        recipient=target_agent,
        msg_type="command",
        payload=worker_brief,
        idempotency_key=f"{chosen['task_id']}_attempt_{chosen['attempts']}",
        expected_version=ver,
        causation_id=chosen.get("last_message_id") or state.get("last_message_id"),
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    chosen["last_message_id"] = msg["message_id"]
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=ver)

    store.append_event(
        "task.assigned",
        "coordinator",
        {"agent": target_agent, "attempt": chosen["attempts"], "lane": chosen_lane},
        task_id=chosen["task_id"],
        causation_id=msg["message_id"],
    )
    store.append_event(
        "task.started",
        target_agent,
        {"attempt": chosen["attempts"], "lane": chosen_lane},
        task_id=chosen["task_id"],
        causation_id=msg["message_id"],
    )

    return {
        "correlation_id": correlation_id,
        "dispatched": True,
        "task_id": chosen["task_id"],
        "agent_id": target_agent,
        "lane": chosen_lane,
        "shared_resources": list(chosen.get("shared_resources", [])),
        "message_id": msg["message_id"],
        "worker_brief": worker_brief,
        "warnings": admission["warnings"],
        "queue": admission["queue"],
        "lanes": admission["lanes"],
    }


def complete_worker(
    state_root: Path,
    correlation_id: str,
    *,
    task_id: str,
    artifact_uri: str,
    tokens: int | None = None,
    evidence_refs: list[str] | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Record Worker completion and produce compact Verifier handoff envelope."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    ver = expected_version if expected_version is not None else state["version"]
    store.assert_version(ver)
    policy = state["policy"]

    if task_id not in state["tasks"]:
        raise KeyError(f"Unknown task_id '{task_id}'")
    task = state["tasks"][task_id]
    if task["status"] != "in_progress":
        raise ValueError(
            f"Task '{task_id}' must be in_progress to complete (current: {task['status']})"
        )

    _assert_uri_unclaimed(state, task_id, artifact_uri)
    # Confirm artifact exists and passes integrity check
    raw_bytes = store.artifacts.get_bytes(artifact_uri, verify_integrity=True)
    if tokens is None:
        brief_text = task["description"] + " " + " ".join(task.get("constraints", []))
        out_text = raw_bytes.decode("utf-8", errors="replace")
        actual_tokens = estimate_tokens_from_text(brief_text + out_text)
        tokens_source = "estimated"
    else:
        actual_tokens = int(tokens)
        tokens_source = "exact"

    _add_spend(state, "worker", actual_tokens, source=tokens_source)
    task["worker_tokens"] = int(task.get("worker_tokens", 0)) + actual_tokens
    if evidence_refs is not None:
        task["evidence_refs"] = list(dict.fromkeys(task["evidence_refs"] + evidence_refs))
    task["artifact_uri"] = artifact_uri
    task["status"] = "awaiting_verification"
    agent_id = task["assigned_agent"] or task["worker_role"]
    record_agent_success(state.setdefault("circuit_breakers", {}), agent_id)

    verifier_handoff = {
        "task_id": task_id,
        "constraints": task["constraints"],
        "candidate_output_ref": artifact_uri,
        "evidence_refs": task["evidence_refs"],
    }
    msg = store.append_message(
        sender="coordinator",
        recipient="verifier",
        msg_type="command",
        payload=verifier_handoff,
        idempotency_key=f"{task_id}_verify_attempt_{task['attempts']}",
        expected_version=ver,
        causation_id=task.get("last_message_id"),
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    task["last_message_id"] = msg["message_id"]
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=ver)

    store.append_event(
        "task.progress",
        agent_id,
        {"artifact_uri": artifact_uri, "tokens": actual_tokens, "tokens_source": tokens_source},
        task_id=task_id,
        causation_id=msg["message_id"],
    )
    store.append_event(
        "task.completed",
        agent_id,
        {"artifact_uri": artifact_uri, "awaiting_verification": True},
        task_id=task_id,
        causation_id=msg["message_id"],
    )

    return {
        "correlation_id": correlation_id,
        "task_id": task_id,
        "status": task["status"],
        "tokens_used": actual_tokens,
        "tokens_source": tokens_source,
        "message_id": msg["message_id"],
        "verifier_handoff": verifier_handoff,
        "budget": compute_budget_summary(state["total_budget"], state["spend_by_role"], policy),
    }


def submit_worker(
    state_root: Path,
    correlation_id: str,
    *,
    task_id: str,
    artifact_uri: str,
    file_path: Path,
    tokens: int | None = None,
    evidence_refs: list[str] | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Single-shot artifact-put + complete-worker + secret-scan handoff."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    if task_id not in state["tasks"]:
        raise KeyError(f"Unknown task_id '{task_id}'")
    task = state["tasks"][task_id]
    if task["status"] != "in_progress":
        raise ValueError(
            f"Task '{task_id}' must be in_progress to submit (current: {task['status']})"
        )

    _assert_uri_unclaimed(state, task_id, artifact_uri)
    raw_bytes = file_path.read_bytes()
    artifact_meta = store.artifacts.put_bytes(artifact_uri, raw_bytes)
    text = raw_bytes.decode("utf-8", errors="replace")
    secret_report = scan_text(text)

    if tokens is None:
        brief_text = task["description"] + " " + " ".join(task.get("constraints", []))
        actual_tokens = estimate_tokens_from_text(brief_text + text)
        tokens_source = "estimated"
    else:
        actual_tokens = int(tokens)
        tokens_source = "exact"

    ver = expected_version if expected_version is not None else state["version"]
    store.assert_version(ver)
    policy = state["policy"]
    _add_spend(state, "worker", actual_tokens, source=tokens_source)
    task["worker_tokens"] = int(task.get("worker_tokens", 0)) + actual_tokens
    task["secret_clean"] = secret_report["clean"]
    if evidence_refs is not None:
        task["evidence_refs"] = list(dict.fromkeys(task["evidence_refs"] + evidence_refs))
    task["artifact_uri"] = artifact_uri
    task["status"] = "awaiting_verification"
    agent_id = task["assigned_agent"] or task["worker_role"]
    record_agent_success(state.setdefault("circuit_breakers", {}), agent_id)

    verifier_handoff = {
        "task_id": task_id,
        "constraints": task["constraints"],
        "candidate_output_ref": artifact_uri,
        "evidence_refs": task["evidence_refs"],
    }
    msg = store.append_message(
        sender="coordinator",
        recipient="verifier",
        msg_type="command",
        payload=verifier_handoff,
        idempotency_key=f"{task_id}_verify_attempt_{task['attempts']}",
        expected_version=ver,
        causation_id=task.get("last_message_id"),
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    task["last_message_id"] = msg["message_id"]
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=ver)

    store.append_event(
        "task.progress",
        agent_id,
        {
            "artifact_uri": artifact_uri,
            "tokens": actual_tokens,
            "tokens_source": tokens_source,
            "secret_clean": secret_report["clean"],
        },
        task_id=task_id,
        causation_id=msg["message_id"],
    )
    store.append_event(
        "task.completed",
        agent_id,
        {"artifact_uri": artifact_uri, "awaiting_verification": True},
        task_id=task_id,
        causation_id=msg["message_id"],
    )

    return {
        "correlation_id": correlation_id,
        "task_id": task_id,
        "status": task["status"],
        "tokens_used": actual_tokens,
        "tokens_source": tokens_source,
        "message_id": msg["message_id"],
        "artifact": artifact_meta,
        "verifier_handoff": verifier_handoff,
        "secret_scan": secret_report,
        "budget": compute_budget_summary(state["total_budget"], state["spend_by_role"], policy),
    }


def apply_verdict(
    state_root: Path,
    correlation_id: str,
    *,
    task_id: str,
    verdict_obj: dict[str, Any],
    tokens: int | None = None,
    strict_secrets: bool = True,
    cache_subtasks: bool = True,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Validate and apply a Verifier four-gate verdict (PASS/REVISE/ESCALATE)."""
    assert_valid("verifier", verdict_obj)
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    ver = expected_version if expected_version is not None else state["version"]
    store.assert_version(ver)
    policy = state["policy"]

    if task_id not in state["tasks"]:
        raise KeyError(f"Unknown task_id '{task_id}'")
    task = state["tasks"][task_id]
    if task["status"] != "awaiting_verification":
        raise ValueError(
            f"Task '{task_id}' must be awaiting_verification (current: {task['status']})"
        )

    effective_verdict = dict(verdict_obj)
    secret_report = None
    artifact_bytes: bytes | None = None
    if task.get("artifact_uri"):
        artifact_bytes = store.artifacts.get_bytes(task["artifact_uri"], verify_integrity=True)
        text = artifact_bytes.decode("utf-8", errors="replace")
        secret_report = scan_text(text)
        task["secret_clean"] = secret_report["clean"]
        if strict_secrets and not secret_report["clean"] and effective_verdict["verdict"] == "PASS":
            effective_verdict["verdict"] = "REVISE"
            effective_verdict["failed_checks"] = list(
                effective_verdict.get("failed_checks", [])
            ) + ["quality_safety:secret_detected"]
            effective_verdict["patch_directives"] = list(
                effective_verdict.get("patch_directives", [])
            ) + [
                f"Remove {secret_report['finding_count']} detected secret(s) from {task['artifact_uri']}."
            ]
            if "gates" in effective_verdict:
                effective_verdict["gates"] = dict(effective_verdict["gates"])
                effective_verdict["gates"]["quality_safety"] = False

    if tokens is None:
        raw_for_est = json.dumps(effective_verdict, separators=(",", ":"))
        if artifact_bytes:
            raw_for_est += artifact_bytes.decode("utf-8", errors="replace")
        actual_tokens = estimate_tokens_from_text(raw_for_est)
        tokens_source = "estimated"
    else:
        actual_tokens = int(tokens)
        tokens_source = "exact"

    _add_spend(state, "verifier", actual_tokens, source=tokens_source)
    task["last_verdict"] = effective_verdict
    decision = effective_verdict["verdict"]
    max_revisions = int(policy.get("max_revisions", 2))
    dlq_entry = None
    subtask_cache_key = None

    if decision == "PASS":
        task["status"] = "verified"
        task["patch_directives"] = []
        artifact_sha = sha256_bytes(artifact_bytes) if artifact_bytes is not None else None
        state.setdefault("verified_buffer", {})[task_id] = {
            "task_id": task_id,
            "artifact_uri": task["artifact_uri"],
            "artifact_sha256": artifact_sha,
            "evidence_refs": task["evidence_refs"],
            "score": effective_verdict["score"],
            "cached_hit": False,
            "tokens_saved": 0,
            "verified_at": utc_now_iso(),
        }
        if (
            cache_subtasks
            and artifact_bytes is not None
            and fingerprint_inputs(task.get("input_refs", []), artifact_store=store.artifacts)
            == task.get("input_fingerprints", {})
            and (secret_report is None or secret_report["clean"])
        ):
            dep_hashes = {
                dep: state["verified_buffer"][dep]["artifact_sha256"]
                for dep in task.get("depends_on", [])
                if dep in state["verified_buffer"]
                and state["verified_buffer"][dep].get("artifact_sha256")
            }
            suffix = Path(task["artifact_uri"].split("blob://", 1)[-1]).suffix or ".out"
            saved_est = int(task.get("worker_tokens", 0)) + actual_tokens
            if saved_est <= 0:
                saved_est = int(task.get("estimated_tokens", 0))
            meta = store.subtask_cache.put(
                task["description"],
                artifact_bytes,
                constraints=task["constraints"],
                input_refs=task.get("input_refs", []),
                evidence_refs=task.get("evidence_refs", []),
                input_fingerprints=task.get("input_fingerprints", {}),
                dep_hashes=dep_hashes,
                score=effective_verdict["score"],
                estimated_tokens_saved=saved_est,
                artifact_suffix=suffix,
                ttl_ms=int(policy.get("cache_ttl_ms", 86400000)),
                source_run_id=correlation_id,
                source_task_id=task_id,
            )
            subtask_cache_key = meta["subtask_key"]
        all_verified = all(t["status"] == "verified" for t in state["tasks"].values())
        if all_verified:
            state["status"] = "ready_to_finalize"
    elif decision == "REVISE":
        task["revisions"] += 1
        if task["revisions"] <= max_revisions:
            task["status"] = "ready"
            task["patch_directives"] = list(effective_verdict["patch_directives"])
        else:
            task["status"] = "escalated"
            decision = "ESCALATE"
            state["status"] = "escalated"
            err = {
                "code": "CONFLICT",
                "severity": "high",
                "retryable": False,
                "retry_after_ms": 0,
                "remediation": "escalate",
                "message": f"Exceeded max_revisions ({max_revisions}) for {task_id}",
            }
            dlq_entry = store.append_dlq(
                task_id=task_id,
                agent_id="verifier",
                error_frame=err,
                last_message_id=task.get("last_message_id"),
                reason=err["message"],
            )
    else:  # ESCALATE
        task["status"] = "escalated"
        state["status"] = "escalated"
        err = {
            "code": "CONFLICT",
            "severity": "high",
            "retryable": False,
            "retry_after_ms": 0,
            "remediation": "escalate",
            "message": "Verifier emitted ESCALATE",
        }
        dlq_entry = store.append_dlq(
            task_id=task_id,
            agent_id="verifier",
            error_frame=err,
            last_message_id=task.get("last_message_id"),
            reason=err["message"],
        )

    recipient = "coordinator" if decision in ("PASS", "REVISE") else "decider"
    msg = store.append_message(
        sender="verifier",
        recipient=recipient,
        msg_type="event",
        payload={"task_id": task_id, "verdict": effective_verdict},
        idempotency_key=f"{task_id}_verdict_{task['attempts']}_{task['revisions']}",
        expected_version=ver,
        causation_id=task.get("last_message_id"),
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    task["last_message_id"] = msg["message_id"]
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=ver)

    return {
        "correlation_id": correlation_id,
        "task_id": task_id,
        "verdict": decision,
        "task_status": task["status"],
        "tokens_used": actual_tokens,
        "tokens_source": tokens_source,
        "subtask_cache_key": subtask_cache_key,
        "revisions": task["revisions"],
        "max_revisions": max_revisions,
        "secret_scan": secret_report,
        "dlq_entry": dlq_entry,
        "all_verified": all(t["status"] == "verified" for t in state["tasks"].values()),
        "message_id": msg["message_id"],
    }


def record_failure(
    state_root: Path,
    correlation_id: str,
    *,
    task_id: str,
    agent_id: str,
    error_frame: dict[str, Any],
    current_time_ms: int | None = None,
    rng: random.Random | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Handle task failure with backoff+jitter, per-agent circuit breaker, and DLQ."""
    assert_valid("error_frame", error_frame)
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    ver = expected_version if expected_version is not None else state["version"]
    store.assert_version(ver)
    policy = state["policy"]
    ts_ms = current_time_ms if current_time_ms is not None else now_ms()

    if task_id not in state["tasks"]:
        raise KeyError(f"Unknown task_id '{task_id}'")
    task = state["tasks"][task_id]
    if task["status"] not in ACTIVE_STATUSES:
        raise ValueError(
            f"Task '{task_id}' must be active to fail (current: {task['status']})"
        )

    breaker, just_tripped = record_agent_failure(
        state.setdefault("circuit_breakers", {}),
        agent_id,
        now_ms=ts_ms,
        threshold=int(policy.get("circuit_breaker_threshold", 3)),
        cooldown_ms=int(policy.get("circuit_breaker_cooldown_ms", 30000)),
    )

    triage = decide_failure_action(
        error_frame,
        attempt=max(1, int(task["attempts"])),
        max_retries=int(policy.get("max_retries", 2)),
        breaker_open=(breaker["state"] == "open"),
        backoff_base_ms=int(policy.get("backoff_base_ms", 500)),
        backoff_cap_ms=int(policy.get("backoff_cap_ms", 10000)),
        rng=rng,
    )

    dlq_entry = None
    if triage["action"] in ("retry", "reassign"):
        task["status"] = "ready"
    else:
        task["status"] = "failed"
        state["status"] = "escalated"
        dlq_entry = store.append_dlq(
            task_id=task_id,
            agent_id=agent_id,
            error_frame=error_frame,
            last_message_id=task.get("last_message_id"),
            reason=triage["reason"],
        )

    store.save_state(state, expected_version=ver)
    store.append_event(
        "task.failed",
        agent_id,
        {
            "error_frame": error_frame,
            "action": triage["action"],
            "retry_delay_ms": triage["retry_delay_ms"],
            "circuit_breaker_tripped": just_tripped,
            "dlq_id": dlq_entry["dlq_id"] if dlq_entry else None,
        },
        task_id=task_id,
        causation_id=task.get("last_message_id"),
    )

    return {
        "correlation_id": correlation_id,
        "task_id": task_id,
        "agent_id": agent_id,
        "action": triage["action"],
        "reason": triage["reason"],
        "retry_delay_ms": triage["retry_delay_ms"],
        "circuit_breaker": breaker,
        "circuit_breaker_tripped": just_tripped,
        "dlq_entry": dlq_entry,
        "task_status": task["status"],
    }


def finalize_run(
    state_root: Path,
    correlation_id: str,
    *,
    decider_tokens: int = 0,
    cache_result: bool = True,
    current_time_ms: int | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Decider final sign-off; blocked unless every task is verified PASS."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    ver = expected_version if expected_version is not None else state["version"]
    store.assert_version(ver)
    policy = state["policy"]

    if not state.get("tasks"):
        raise ValueError("Cannot finalize a run with no registered tasks")
    unverified = [
        tid for tid, t in state["tasks"].items() if t["status"] != "verified"
    ]
    if unverified:
        raise ValueError(
            f"Cannot finalize: unverified tasks remain: {', '.join(sorted(unverified))}"
        )

    for tid, buf in state["verified_buffer"].items():
        approved = buf.get("artifact_sha256")
        if approved:
            data = store.artifacts.get_bytes(buf["artifact_uri"], verify_integrity=False)
            if sha256_bytes(data) != approved:
                raise ValueError(
                    f"Cannot finalize: artifact for '{tid}' changed after verification"
                )

    _add_spend(state, "decider", decider_tokens)
    delivery = {
        "delivered_at": utc_now_iso(),
        "source": "verified_pipeline",
        "artifacts": {
            tid: buf["artifact_uri"]
            for tid, buf in sorted(state["verified_buffer"].items())
        },
        "artifact_sha256": {
            tid: buf.get("artifact_sha256")
            for tid, buf in sorted(state["verified_buffer"].items())
        },
    }
    state["status"] = "completed"
    state["final_delivery"] = delivery

    cache_entry = None
    in_fps = fingerprint_inputs(state.get("input_refs", []), artifact_store=store.artifacts)
    if cache_result and state.get("input_fingerprints", in_fps) == in_fps:
        cache_entry = store.cache.put(
            state["goal"],
            delivery,
            constraints=state["constraints"],
            input_refs=state["input_refs"],
            input_fingerprints=in_fps,
            ttl_ms=int(policy.get("cache_ttl_ms", 86400000)),
            source_run_id=correlation_id,
            current_time_ms=current_time_ms,
        )

    msg = store.append_message(
        sender="decider",
        recipient="user",
        msg_type="artifact",
        payload=delivery,
        idempotency_key=f"{correlation_id}_finalize",
        expected_version=ver,
        causation_id=state.get("last_message_id"),
        ttl_ms=int(policy["default_ttl_ms"]),
    )
    state["last_message_id"] = msg["message_id"]
    store.save_state(state, expected_version=ver)

    return {
        "correlation_id": correlation_id,
        "status": "completed",
        "delivery": delivery,
        "cache_key": cache_entry["cache_key"] if cache_entry else None,
        "cache_tokens_saved": int(state.get("cache_tokens_saved", 0)),
        "budget": compute_budget_summary(state["total_budget"], state["spend_by_role"], policy),
        "message_id": msg["message_id"],
    }


def get_status(
    state_root: Path,
    correlation_id: str,
    *,
    ca: float | None = None,
    cs: float | None = None,
    mean_service_time_ms: float | None = None,
) -> dict[str, Any]:
    """Return full run status, OR metrics, budget ledger, buffer, and DLQ counts."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    policy = state["policy"]
    counts: dict[str, int] = {}
    cached_tasks: list[str] = []
    for tid, task in state.get("tasks", {}).items():
        s = task["status"]
        counts[s] = counts.get(s, 0) + 1
        if task.get("cached_hit"):
            cached_tasks.append(tid)

    ind_wip, sh_wip, awaiting_qa = _lane_wip_counts(state)
    lanes = compute_two_lane_metrics(
        independent_wip=ind_wip,
        shared_wip=sh_wip,
        awaiting_qa=awaiting_qa,
        policy=policy,
        ca=ca,
        cs=cs,
        mean_service_time_ms=mean_service_time_ms,
    )
    queue = compute_queue_metrics(
        _active_wip(state),
        policy,
        ca=ca,
        cs=cs,
        mean_service_time_ms=mean_service_time_ms,
    )
    budget = compute_budget_summary(state["total_budget"], state["spend_by_role"], policy)
    dlq_entries = read_jsonl(store.dlq_path)
    events = read_jsonl(store.events_path)

    return {
        "correlation_id": correlation_id,
        "version": state["version"],
        "status": state["status"],
        "tier": state["tier"],
        "plan_id": state["plan_id"],
        "task_counts": counts,
        "cached_tasks": cached_tasks,
        "cache_tokens_saved": int(state.get("cache_tokens_saved", 0)),
        "spend_sources": state.get("spend_sources", {"exact": 0, "estimated": 0}),
        "verified_buffer": state["verified_buffer"],
        "queue": queue,
        "lanes": lanes,
        "budget": budget,
        "cost": summarize_run_cost(state),
        "circuit_breakers": state["circuit_breakers"],
        "event_count": len(events),
        "dlq_count": len(dlq_entries),
        "final_delivery": state["final_delivery"],
    }


def record_token_io(
    state_root: Path,
    correlation_id: str,
    *,
    input_tokens: int,
    output_tokens: int,
    model: str | None = None,
) -> dict[str, Any]:
    """Accumulate exact provider-reported input/output token counts for USD billing math."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    io = state.setdefault("token_io_totals", {"input_tokens": 0, "output_tokens": 0})
    io["input_tokens"] = int(io.get("input_tokens", 0)) + max(0, int(input_tokens))
    io["output_tokens"] = int(io.get("output_tokens", 0)) + max(0, int(output_tokens))
    if model:
        state["model"] = model
    store.save_state(state, expected_version=state["version"])
    return summarize_run_cost(state)


def save_runner_meta(
    state_root: Path,
    correlation_id: str,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """Persist non-secret runner metadata (provider, model, input files) for resume."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    state["runner"] = dict(meta)
    store.save_state(state, expected_version=state["version"])
    return state["runner"]


def reset_interrupted_tasks(
    state_root: Path,
    correlation_id: str,
) -> list[str]:
    """Return any task stuck in in_progress back to ready so a crashed run can resume safely."""
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    reset_ids: list[str] = []
    for tid, task in state.get("tasks", {}).items():
        if task.get("status") == "in_progress":
            task["status"] = "ready"
            reset_ids.append(tid)
    if reset_ids:
        store.save_state(state, expected_version=state["version"])
        for tid in reset_ids:
            store.append_event(
                "task.progress",
                "coordinator",
                {"note": "reset_interrupted_task_for_resume"},
                task_id=tid,
                causation_id=state.get("last_message_id"),
            )
    return reset_ids


def log_heartbeat(
    state_root: Path,
    correlation_id: str,
    agent_id: str,
    note: str = "alive",
) -> dict[str, Any]:
    store = RunStore(state_root, correlation_id)
    state = store.load_state()
    return store.append_event(
        "agent.heartbeat",
        agent_id,
        {"note": note},
        causation_id=state.get("last_message_id"),
    )
