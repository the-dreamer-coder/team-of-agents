"""Fault tolerance: exponential backoff + jitter, circuit breaker, error triage."""

from __future__ import annotations

import random
from typing import Any


def compute_backoff_ms(
    attempt: int,
    base_ms: int = 500,
    cap_ms: int = 10000,
    rng: random.Random | None = None,
) -> int:
    """Compute bounded exponential backoff with equal jitter (in milliseconds)."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    ceiling = min(cap_ms, base_ms * (2 ** (attempt - 1)))
    half = ceiling / 2.0
    chooser = rng if rng is not None else random
    return int(round(half + chooser.uniform(0.0, half)))


def get_breaker_state(
    breakers: dict[str, dict[str, Any]],
    agent_id: str,
    now_ms: int,
) -> dict[str, Any]:
    """Return normalized circuit breaker state for an agent."""
    entry = dict(
        breakers.get(
            agent_id,
            {
                "state": "closed",
                "consecutive_failures": 0,
                "opened_at_ms": None,
                "cooldown_until_ms": None,
            },
        )
    )
    if entry["state"] == "open":
        cooldown_until = entry.get("cooldown_until_ms")
        if cooldown_until is not None and now_ms >= int(cooldown_until):
            entry["state"] = "half_open"
    return entry


def is_agent_available(
    breakers: dict[str, dict[str, Any]],
    agent_id: str,
    now_ms: int,
) -> bool:
    """Check whether an agent can accept a dispatch (closed or half_open)."""
    return get_breaker_state(breakers, agent_id, now_ms)["state"] != "open"


def record_agent_success(
    breakers: dict[str, dict[str, Any]],
    agent_id: str,
) -> dict[str, Any]:
    """Reset consecutive failure count and close circuit breaker on success."""
    state = {
        "state": "closed",
        "consecutive_failures": 0,
        "opened_at_ms": None,
        "cooldown_until_ms": None,
    }
    breakers[agent_id] = state
    return state


def record_agent_failure(
    breakers: dict[str, dict[str, Any]],
    agent_id: str,
    *,
    now_ms: int,
    threshold: int = 3,
    cooldown_ms: int = 30000,
) -> tuple[dict[str, Any], bool]:
    """Record a fault and trip the breaker if threshold reached or half-open fails.

    Returns (updated_state, just_tripped).
    """
    current = get_breaker_state(breakers, agent_id, now_ms)
    was_open_or_half = current["state"] == "half_open"
    failures = int(current["consecutive_failures"]) + 1
    just_tripped = False

    if was_open_or_half or failures >= threshold:
        updated = {
            "state": "open",
            "consecutive_failures": failures,
            "opened_at_ms": now_ms,
            "cooldown_until_ms": now_ms + cooldown_ms,
        }
        just_tripped = current["state"] != "open"
    else:
        updated = {
            "state": "closed",
            "consecutive_failures": failures,
            "opened_at_ms": None,
            "cooldown_until_ms": None,
        }

    breakers[agent_id] = updated
    return updated, just_tripped


def decide_failure_action(
    error_frame: dict[str, Any],
    *,
    attempt: int,
    max_retries: int,
    breaker_open: bool,
    backoff_base_ms: int = 500,
    backoff_cap_ms: int = 10000,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Determine retry, reassign, or escalate (DLQ) action for a failed task."""
    retryable = bool(error_frame.get("retryable", False))
    requested = error_frame.get("remediation", "escalate")
    retry_after = int(error_frame.get("retry_after_ms", 0))

    if breaker_open:
        if retryable and attempt <= max_retries:
            return {
                "action": "reassign",
                "send_to_dlq": False,
                "reason": "Agent circuit breaker is open; reassigning retryable task",
                "retry_delay_ms": max(
                    retry_after,
                    compute_backoff_ms(attempt, backoff_base_ms, backoff_cap_ms, rng),
                ),
            }
        return {
            "action": "escalate",
            "send_to_dlq": True,
            "reason": "Agent circuit breaker is open and retries exhausted or non-retryable",
            "retry_delay_ms": 0,
        }

    if requested == "retry" and retryable and attempt <= max_retries:
        delay = max(
            retry_after,
            compute_backoff_ms(attempt, backoff_base_ms, backoff_cap_ms, rng),
        )
        return {
            "action": "retry",
            "send_to_dlq": False,
            "reason": f"Transient failure; retry {attempt}/{max_retries}",
            "retry_delay_ms": delay,
        }

    if requested == "reassign" and retryable and attempt <= max_retries:
        return {
            "action": "reassign",
            "send_to_dlq": False,
            "reason": f"Reassigning task ({attempt}/{max_retries})",
            "retry_delay_ms": retry_after,
        }

    return {
        "action": "escalate",
        "send_to_dlq": True,
        "reason": (
            "Non-retryable error or max retries exceeded; routed to DLQ"
        ),
        "retry_delay_ms": 0,
    }
