"""Per-model LLM cost rates (P2-3 / G10 fix).

The old code recorded every turn as ``model="automatic"`` at a flat
``6e-7`` USD/token — understating Claude Sonnet 5.5 by ~10x, which
made the daily budget cap decorative (it enforced ~10x the real
spend before tripping). Cost is now computed from the REAL model id
and published per-token rates; unknown models fall back to the
gateway's generic rate and are flagged as estimates.
"""

from __future__ import annotations

#: (input USD / 1M tokens, output USD / 1M tokens), vendor list prices.
MODEL_RATES: dict[str, tuple[float, float]] = {
    # Anthropic Claude Sonnet 5.5 (gateway / direct).
    "anthropic/claude-sonnet-5.5": (3.0, 15.0),
    "claude-sonnet-5.5": (3.0, 15.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    # Anthropic Claude Haiku 5.5 — the live model. Vendor list price
    # $0.10 in / $0.50 out per 1M tokens (was falling back to the
    # generic $0.60/$0.60 rate, overstating spend ~5.4x).
    "anthropic/claude-haiku-5.5": (0.10, 0.50),
    "claude-haiku-5.5": (0.10, 0.50),
    # Qwen 3.8 Omni Flash via Vercel AI Gateway (platform default).
    "qwen/qwen3-omni-flash": (0.15, 0.6),
    "qwen3-omni-flash": (0.15, 0.6),
    # OpenAI GPT-5-mini class (gateway).
    "openai/gpt-5-mini": (0.25, 2.0),
    "gpt-5-mini": (0.25, 2.0),
}

#: Fallback rate for an unlisted model (generic gateway rate).
FALLBACK_RATE = (0.6, 0.6)

#: The old flat rate, kept only so tests can assert it is gone.
LEGACY_FLAT_RATE = 0.0000006


def cost_usd(model: str | None, tokens_in: int, tokens_out: int) -> float:
    """USD cost of a turn from the real model id and token counts."""
    rate_in, rate_out = MODEL_RATES.get((model or "").strip().lower(), FALLBACK_RATE)
    return round(
        (tokens_in * rate_in + tokens_out * rate_out) / 1_000_000, 6
    )


def model_rate_known(model: str | None) -> bool:
    return (model or "").strip().lower() in MODEL_RATES
