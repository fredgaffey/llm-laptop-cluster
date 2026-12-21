"""API list prices, to turn Claude Code token usage into its API-equivalent value.

USD per million tokens: (input, cache write 5 min, cache write 1 h, cache read, output).
Source: platform.claude.com/docs/en/about-claude/pricing, read 2026-12-21.
Long context is standard price for these models, except Haiku 5.5 above 100k
prompt tokens (input + cache reads + cache writes), which costs 5x.
"""
from __future__ import annotations

PRICES = {
    "claude-fable-5-2":  (8.0, 10.0, 16.0, 0.20, 40.0),
    "claude-fable-5-1":  (10.0, 12.5, 20.0, 0.25, 50.0),
    "claude-fable-5":    (10.0, 12.5, 20.0, 1.00, 50.0),
    "claude-opus-5-5":   (4.0, 5.0, 8.0, 0.20, 20.0),
    "claude-opus-5":     (5.0, 6.25, 10.0, 0.50, 25.0),
    "claude-opus-4":     (5.0, 6.25, 10.0, 0.50, 25.0),   # 4.5 - 4.8
    "claude-sonnet-5-5": (2.0, 2.5, 4.0, 0.10, 10.0),
    "claude-sonnet-5":   (2.0, 2.5, 4.0, 0.20, 10.0),
    "claude-sonnet-4":   (3.0, 3.75, 6.0, 0.30, 15.0),    # 4.5 / 4.6
    "claude-haiku-5-5":  (0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4":    (1.0, 1.25, 2.0, 0.10, 5.0),
}
HAIKU_55_LONG = (0.50, 0.625, 1.0, 0.05, 2.50)    # prompt > 100k tokens
# Old reports only say the family: price them at the family's current model.
FAMILY = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-5",
          "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}


def price_row(model: str) -> tuple:
    m = (model or "").lower()
    if m in FAMILY:
        m = FAMILY[m]
    for key in sorted(PRICES, key=len, reverse=True):     # longest prefix wins
        if m.startswith(key):
            return PRICES[key]
    for fam, key in FAMILY.items():
        if fam in m:
            return PRICES[key]
    return PRICES["claude-opus-5-5"]


def message_usd(model: str, inp: int, cache_w5: int, cache_w1h: int, cache_r: int, out: int) -> float:
    """API value of one message's usage."""
    p = price_row(model)
    if (model or "").lower().startswith("claude-haiku-5-5") and inp + cache_w5 + cache_w1h + cache_r > 100_000:
        p = HAIKU_55_LONG
    return (inp * p[0] + cache_w5 * p[1] + cache_w1h * p[2] + cache_r * p[3] + out * p[4]) / 1e6


def bucket_usd(model: str, b: dict) -> float:
    """API value of an aggregated bucket {input, cacheWrite, cacheRead, output, [usd]}.
    Uses the exact per-message sum when the bucket carries one."""
    if b.get("usd") is not None:
        return float(b["usd"])
    return message_usd(model, b.get("input", 0), b.get("cacheWrite", 0), 0, b.get("cacheRead", 0), b.get("output", 0))
