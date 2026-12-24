"""Lightweight USD cost estimation and cache-savings helpers (zero dependencies)."""

from __future__ import annotations

from typing import Any

# Conservative blended fallback ratio when only total tokens are recorded
# (typical multi-agent runs are ~75% input / ~25% output tokens).
DEFAULT_INPUT_SHARE = 0.75
DEFAULT_OUTPUT_SHARE = 0.25


def lookup_model_price(
    model: str | None,
    pricing_table: dict[str, dict[str, float]] | None = None,
) -> dict[str, float]:
    """Return {"input": usd_per_1m, "output": usd_per_1m} for a model name."""
    table = pricing_table or {}
    if not model:
        return {"input": 0.0, "output": 0.0}
    if model in table:
        return {
            "input": float(table[model].get("input", 0.0)),
            "output": float(table[model].get("output", 0.0)),
        }
    low = model.casefold()
    for name, rate in table.items():
        if name.casefold() in low or low in name.casefold():
            return {
                "input": float(rate.get("input", 0.0)),
                "output": float(rate.get("output", 0.0)),
            }
    return {"input": 0.0, "output": 0.0}


def estimate_cost_usd(
    input_tokens: int,
    output_tokens: int,
    model: str | None,
    pricing_table: dict[str, dict[str, float]] | None = None,
) -> float:
    """Compute USD cost from exact input/output token counts."""
    rate = lookup_model_price(model, pricing_table)
    cost = (max(0, int(input_tokens)) / 1_000_000.0) * rate["input"] + (
        max(0, int(output_tokens)) / 1_000_000.0
    ) * rate["output"]
    return round(cost, 6)


def estimate_blended_cost_usd(
    total_tokens: int,
    model: str | None,
    pricing_table: dict[str, dict[str, float]] | None = None,
) -> float:
    """Estimate USD cost when only total token count is known (e.g. cache savings)."""
    tok = max(0, int(total_tokens))
    in_tok = round(tok * DEFAULT_INPUT_SHARE)
    out_tok = tok - in_tok
    return estimate_cost_usd(in_tok, out_tok, model, pricing_table)


def summarize_run_cost(state: dict[str, Any]) -> dict[str, Any]:
    """Compute exact/estimated USD spend and cache savings summary for a run."""
    policy = state.get("policy", {})
    table = policy.get("model_pricing_usd_per_1m", {})
    model = state.get("model") or policy.get("default_model") or "mock"
    in_out = state.get("token_io_totals")
    if isinstance(in_out, dict) and (in_out.get("input_tokens", 0) or in_out.get("output_tokens", 0)):
        cost_usd = estimate_cost_usd(
            int(in_out.get("input_tokens", 0)),
            int(in_out.get("output_tokens", 0)),
            model,
            table,
        )
        cost_basis = "exact_io"
    else:
        total_tok = sum(int(v) for v in state.get("spend_by_role", {}).values())
        cost_usd = estimate_blended_cost_usd(total_tok, model, table)
        cost_basis = "blended_total"
    saved_tok = int(state.get("cache_tokens_saved", 0))
    saved_usd = estimate_blended_cost_usd(saved_tok, model, table)
    return {
        "model": model,
        "cost_usd": cost_usd,
        "saved_usd": saved_usd,
        "cost_basis": cost_basis,
        "rates_per_1m": lookup_model_price(model, table),
    }
