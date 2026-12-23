"""Token pricing: `cost_of(usage, model)` from the `cost.pricing` table (USD per MTok)."""

from __future__ import annotations

from collections.abc import Mapping

from factory.cost.config import Price
from factory.models import Usage


def price_for(model: str, pricing: Mapping[str, Price]) -> Price | None:
    """Exact key, else the longest key contained in the model id (`claude-sonnet-5-6` → `sonnet`)."""
    m = model.lower()
    if m in pricing:
        return pricing[m]
    hits = [k for k in pricing if k.lower() in m]
    return pricing[max(hits, key=len)] if hits else None


def cost_of(usage: Usage, model: str, pricing: Mapping[str, Price]) -> float | None:
    """Computed USD cost of `usage` on `model`; None when the model has no price."""
    p = price_for(model, pricing)
    if p is None:
        return None
    return (
        usage.input_tokens * p.input
        + usage.output_tokens * p.output
        + usage.cache_read_tokens * p.cache_read
        + usage.cache_write_tokens * p.cache_write
    ) / 1_000_000


def effective_cost(reported: float, computed: float | None, estimated: bool) -> float:
    """The runner's `total_cost_usd` when present; else the computed price (usage estimated/unreported)."""
    if reported > 0 and not estimated:
        return reported
    return computed if computed is not None else reported


def drifted(reported: float, computed: float | None, ratio: float) -> bool:
    return reported > 0 and computed is not None and abs(reported - computed) / reported > ratio
