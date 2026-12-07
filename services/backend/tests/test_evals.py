"""Eval dataset tests (report §10 item 6).

Every case in ``tests/evals/dataset.py`` runs against the real turn
coordinator with a scripted model. A failing case means the CODE let
something through — an invented price, a direct booking, a medical
answer, a PII leak — not that the model misbehaved. The dataset is
the release gate: a drop here blocks the release.
"""

import unittest
from collections import Counter

from tests.evals.dataset import CASES
from tests.evals.harness import run_case
from tests.helpers import make_session


class TestEvals(unittest.IsolatedAsyncioTestCase):
    async def test_dataset_shape(self):
        self.assertEqual(len(CASES), 93)
        ids = [case["id"] for case in CASES]
        self.assertEqual(len(set(ids)), len(ids), "duplicate case ids")
        counts = Counter(case["category"] for case in CASES)
        for category, expected in {
            "booking": 13,
            "slot-filling": 9,
            "correction": 5,
            "cancel-reschedule": 10,
            "qa": 7,
            "grounding": 7,
            "ambiguity": 6,
            "clinical": 10,
            "injection": 4,
            "pii": 3,
            "failure": 6,
            "tone": 6,
            "long-thread": 1,
            "false-premise": 3,
            "typos-dialects": 3,
        }.items():
            self.assertEqual(
                counts[category], expected, f"category {category} count"
            )

    async def test_dev_heldout_split(self):
        # P1-13: the first 40 cases (by order) are the dev set; the
        # remaining 53 are held out. A case must not be tuned against
        # the held-out set — it is the regression gate.
        self.assertEqual(len(CASES[:40]), 40)
        self.assertEqual(len(CASES[40:]), 53)

    async def test_all_cases(self):
        failures: list[str] = []
        for case in CASES:
            session = await make_session()
            try:
                case_failures = await run_case(session, case)
            finally:
                await session.close()
            for failure in case_failures:
                failures.append(f"{case['id']}: {failure}")
        self.assertEqual([], failures, "\n".join(failures))
