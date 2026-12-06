"""What a run cost, for an agent CLI that reports tokens but no money.

`agent.prices` in the configuration is a table: model -> USD per one million tokens (`input`, `cached_input`,
`output`, and `cache_write` where a provider charges for writing the cache). The factory needs the cost of every
run for the ticket's budget, so a role in such a CLI needs a price for its model (harness.problems says so).
"""
from __future__ import annotations


def table(cfg: dict) -> dict:
    return (cfg.get("agent") or {}).get("prices") or {}


def known(cfg: dict, model: str) -> bool:
    return isinstance(table(cfg).get(model), dict)


def cost(cfg: dict, model: str, tokens: dict) -> float:
    """USD for these tokens (input, output, cache_read, cache_write); 0 for a model without a price."""
    price = table(cfg).get(model)
    if not isinstance(price, dict) or not tokens:
        return 0.0
    fresh = float(price.get("input") or 0)
    per = {"input": fresh, "output": float(price.get("output") or 0),
           "cache_read": float(price.get("cached_input", fresh) or 0),
           "cache_write": float(price.get("cache_write", fresh) or 0)}
    return sum(int(tokens.get(kind) or 0) * usd for kind, usd in per.items()) / 1_000_000
