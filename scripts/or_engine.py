"""Operations-Research admission control, queuing math, DBR, and budget ledger."""

from __future__ import annotations

import math
from typing import Any

ORCHESTRATOR_ROLES = frozenset({"decider", "planner", "coordinator"})
QA_ROLES = frozenset({"verifier", "decider"})


def littles_law_wip(arrival_rate: float, avg_cycle_time: float) -> float:
    """Compute Work-In-Progress L = λ * W."""
    if arrival_rate < 0 or avg_cycle_time < 0:
        raise ValueError("arrival_rate and avg_cycle_time must be non-negative")
    return arrival_rate * avg_cycle_time


def utilization_factor(rho: float) -> float:
    """Compute baseline queuing utilization factor U = ρ / (1 - ρ)."""
    if rho < 0:
        raise ValueError("rho must be non-negative")
    if rho >= 1.0:
        return math.inf
    return rho / (1.0 - rho)


def kingman_wait_time(
    rho: float,
    ca: float,
    cs: float,
    mean_service_time_ms: float,
) -> float:
    """Compute full Kingman G/G/1 expected queue wait time.

    E[Wq] ≈ ((c_a^2 + c_s^2) / 2) * (ρ / (1 - ρ)) * τ
    """
    if rho < 0:
        raise ValueError("rho must be non-negative")
    if ca < 0 or cs < 0:
        raise ValueError("ca and cs must be non-negative")
    if mean_service_time_ms < 0:
        raise ValueError("mean_service_time_ms must be non-negative")
    if rho >= 1.0:
        return math.inf
    variance_term = (ca * ca + cs * cs) / 2.0
    return variance_term * (rho / (1.0 - rho)) * mean_service_time_ms


def compute_budget_summary(
    total_budget: int,
    spend_by_role: dict[str, int],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Summarize shared budget ledger, QA reserve, and orchestrator overhead."""
    qa_ratio = float(policy.get("qa_reserve_ratio", 0.15))
    overhead_max_ratio = float(policy.get("overhead_max_ratio", 0.15))
    qa_reserve = math.ceil(total_budget * qa_ratio)

    total_spent = sum(int(v) for v in spend_by_role.values())
    orchestrator_spent = sum(
        int(spend_by_role.get(role, 0)) for role in ORCHESTRATOR_ROLES
    )
    qa_spent = sum(int(spend_by_role.get(role, 0)) for role in QA_ROLES)
    remaining_total = max(0, total_budget - total_spent)

    # Reserve only applies to the portion of QA budget not already consumed.
    qa_reserve_remaining = max(0, qa_reserve - qa_spent)
    remaining_execution = max(0, remaining_total - qa_reserve_remaining)
    overhead_ratio = (orchestrator_spent / total_budget) if total_budget > 0 else 0.0

    return {
        "total_budget": total_budget,
        "total_spent": total_spent,
        "remaining_total": remaining_total,
        "qa_reserve_target": qa_reserve,
        "qa_reserve_remaining": qa_reserve_remaining,
        "remaining_execution_budget": remaining_execution,
        "orchestrator_spent": orchestrator_spent,
        "overhead_ratio": round(overhead_ratio, 4),
        "overhead_max_ratio": overhead_max_ratio,
        "overhead_exceeded": overhead_ratio > overhead_max_ratio,
        "spend_by_role": dict(spend_by_role),
    }


def compute_queue_metrics(
    active_wip: int,
    policy: dict[str, Any],
    *,
    wip_max_override: int | None = None,
    arrival_rate: float | None = None,
    avg_cycle_time_ms: float | None = None,
    ca: float | None = None,
    cs: float | None = None,
    mean_service_time_ms: float | None = None,
) -> dict[str, Any]:
    """Compute live queuing metrics for the Coordinator Drum-Buffer-Rope gate."""
    wip_max = int(
        wip_max_override
        if wip_max_override is not None
        else policy.get("shared_wip_max", policy.get("wip_max", 3))
    )
    rho_max = float(policy.get("rho_max", 0.8))
    ca_val = float(ca if ca is not None else policy.get("default_ca", 1.0))
    cs_val = float(cs if cs is not None else policy.get("default_cs", 1.0))
    tau_ms = float(
        mean_service_time_ms
        if mean_service_time_ms is not None
        else policy.get("default_mean_service_time_ms", 5000.0)
    )

    # Effective utilization against the lane's capacity
    rho = (active_wip / wip_max) if wip_max > 0 else 1.0
    u_factor = utilization_factor(rho)
    wq_ms = kingman_wait_time(rho, ca_val, cs_val, tau_ms)

    # Little's Law: L = λ * W (use cycle time in seconds when rate is per-second)
    if arrival_rate is not None and avg_cycle_time_ms is not None:
        cycle_s = avg_cycle_time_ms / 1000.0
        littles_l = littles_law_wip(arrival_rate, cycle_s)
        lam = arrival_rate
        w_s = cycle_s
    else:
        w_s = tau_ms / 1000.0
        lam = (active_wip / w_s) if w_s > 0 else 0.0
        littles_l = littles_law_wip(lam, w_s)

    return {
        "active_wip": active_wip,
        "wip_max": wip_max,
        "rho": round(rho, 4),
        "rho_max": rho_max,
        "utilization_factor": None if math.isinf(u_factor) else round(u_factor, 4),
        "kingman_expected_wait_ms": None if math.isinf(wq_ms) else round(wq_ms, 2),
        "ca": ca_val,
        "cs": cs_val,
        "mean_service_time_ms": tau_ms,
        "littles_law": {
            "L": round(littles_l, 4),
            "lambda_per_s": round(lam, 4),
            "W_s": round(w_s, 4),
        },
        "wip_saturated": active_wip >= wip_max,
        "rho_throttled": rho >= rho_max,
    }


def compute_two_lane_metrics(
    *,
    independent_wip: int,
    shared_wip: int,
    awaiting_qa: int,
    policy: dict[str, Any],
    ca: float | None = None,
    cs: float | None = None,
    mean_service_time_ms: float | None = None,
) -> dict[str, Any]:
    """Compute separate metrics for independent workers, shared Drum lane, and QA buffer."""
    ind_max = int(policy.get("independent_wip_max", 12))
    shared_max = int(policy.get("shared_wip_max", policy.get("wip_max", 3)))
    qa_buffer_max = int(policy.get("qa_buffer_max", 6))

    independent = compute_queue_metrics(
        independent_wip,
        policy,
        wip_max_override=ind_max,
        ca=ca,
        cs=cs,
        mean_service_time_ms=mean_service_time_ms,
    )
    shared = compute_queue_metrics(
        shared_wip,
        policy,
        wip_max_override=shared_max,
        ca=ca,
        cs=cs,
        mean_service_time_ms=mean_service_time_ms,
    )
    return {
        "independent": independent,
        "shared": shared,
        "qa_buffer": {
            "awaiting_qa": awaiting_qa,
            "qa_buffer_max": qa_buffer_max,
            "saturated": awaiting_qa >= qa_buffer_max,
        },
    }


def evaluate_admission(
    *,
    active_wip: int,
    total_budget: int,
    spend_by_role: dict[str, int],
    estimated_tokens: int,
    role: str,
    policy: dict[str, Any],
    priority: str = "normal",
    check_wip: bool = True,
    lane: str = "shared",
    independent_wip: int | None = None,
    shared_wip: int | None = None,
    awaiting_qa: int = 0,
) -> dict[str, Any]:
    """Decide whether a dispatch/operation is admitted under adaptive two-lane OR rules.

    - Independent lane: scales wide up to independent_wip_max (no premature rho throttle),
      pausing only when full or when the Verifier QA buffer is saturated.
    - Shared / Drum lane: enforces tight shared_wip_max AND rho_max to avoid nonlinear
      queue wait-time spikes at the shared bottleneck.
    """
    reasons: list[str] = []
    warnings: list[str] = []

    ind_count = independent_wip if independent_wip is not None else 0
    sh_count = shared_wip if shared_wip is not None else active_wip
    lanes = compute_two_lane_metrics(
        independent_wip=ind_count,
        shared_wip=sh_count,
        awaiting_qa=awaiting_qa,
        policy=policy,
    )
    queue = lanes["independent"] if lane == "independent" else lanes["shared"]
    budget = compute_budget_summary(total_budget, spend_by_role, policy)

    if check_wip:
        if lanes["qa_buffer"]["saturated"]:
            reasons.append(
                f"QA buffer full ({lanes['qa_buffer']['awaiting_qa']}/{lanes['qa_buffer']['qa_buffer_max']}); "
                "verify waiting outputs before pulling more work"
            )
        elif lane == "independent":
            if queue["wip_saturated"]:
                reasons.append(
                    f"Independent WIP cap reached ({queue['active_wip']}/{queue['wip_max']})"
                )
        else:
            if queue["wip_saturated"]:
                reasons.append(
                    f"WIP cap reached ({queue['active_wip']}/{queue['wip_max']})"
                )
            elif queue["rho_throttled"]:
                reasons.append(
                    f"Utilization throttle active (rho={queue['rho']} >= {queue['rho_max']})"
                )

    # Hard budget check with QA safety reserve
    if role in QA_ROLES:
        if estimated_tokens > budget["remaining_total"]:
            reasons.append(
                f"Insufficient total budget ({budget['remaining_total']} < {estimated_tokens})"
            )
    else:
        if estimated_tokens > budget["remaining_execution_budget"]:
            reasons.append(
                f"Insufficient execution budget protecting QA reserve "
                f"({budget['remaining_execution_budget']} < {estimated_tokens})"
            )

    # Overhead guard (~15% default)
    if budget["overhead_exceeded"]:
        msg = (
            f"Orchestrator overhead {budget['overhead_ratio']:.1%} exceeds "
            f"{budget['overhead_max_ratio']:.1%}"
        )
        if priority == "low":
            reasons.append(f"Low-priority subtask deferred: {msg}")
        else:
            warnings.append(msg)

    return {
        "allowed": len(reasons) == 0,
        "lane": lane,
        "reasons": reasons,
        "warnings": warnings,
        "queue": queue,
        "lanes": lanes,
        "budget": budget,
    }
