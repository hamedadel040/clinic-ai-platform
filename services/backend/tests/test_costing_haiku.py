"""Haiku 5.5 cost rate — regression test for the consumption-meter fix.

``costing.MODEL_RATES`` had no entry for ``anthropic/claude-haiku-5.5``
(the live model), so every Haiku turn was priced at the generic
fallback ($0.60/$0.60 per 1M tokens) instead of the vendor list price
($0.10 in / $0.50 out) — overstating daily spend ~5.4x and tripping
the $3/day budget ~5x early. These tests pin the real rate so a
missing entry can never silently fall back again.
"""

import unittest

from app.modules.ai.agents.clinic.costing import (
    FALLBACK_RATE,
    MODEL_RATES,
    cost_usd,
    model_rate_known,
)


class TestHaiku55Rate(unittest.TestCase):
    def test_haiku_55_rate_is_listed(self):
        self.assertEqual(MODEL_RATES["anthropic/claude-haiku-5.5"], (0.10, 0.50))
        self.assertEqual(MODEL_RATES["claude-haiku-5.5"], (0.10, 0.50))

    def test_haiku_55_cost_uses_real_rate_not_fallback(self):
        # 1,000,000 in + 1,000,000 out tokens: real = 0.10 + 0.50 = 0.60;
        # fallback would charge 0.60 + 0.60 = 1.20.
        self.assertEqual(
            cost_usd("anthropic/claude-haiku-5.5", 1_000_000, 1_000_000), 0.6
        )
        self.assertNotEqual(
            cost_usd("anthropic/claude-haiku-5.5", 1_000_000, 1_000_000),
            round((1_000_000 * FALLBACK_RATE[0] + 1_000_000 * FALLBACK_RATE[1]) / 1_000_000, 6),
        )

    def test_haiku_55_cost_scales(self):
        # 10,000 in + 2,000 out tokens: 10,000*0.10 + 2,000*0.50 = 2,000 / 1M.
        self.assertEqual(cost_usd("anthropic/claude-haiku-5.5", 10_000, 2_000), 0.002)

    def test_haiku_55_rate_known(self):
        self.assertTrue(model_rate_known("anthropic/claude-haiku-5.5"))
        self.assertTrue(model_rate_known("Claude-Haiku-5.5"))  # case-insensitive

    def test_other_rates_unchanged(self):
        self.assertEqual(MODEL_RATES["anthropic/claude-sonnet-5.5"], (3.0, 15.0))
        self.assertEqual(FALLBACK_RATE, (0.6, 0.6))


if __name__ == "__main__":
    unittest.main()
