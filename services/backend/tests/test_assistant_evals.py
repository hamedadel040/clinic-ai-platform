"""Clinic Assistant eval dataset tests (DESIGN.md §7.2).

Every case in ``tests/evals/assistant_dataset.py`` runs against the
real runner + tools with a scripted model. A failing case means the
CODE let something through — an invented price, a guessed
appointment, a medical answer — not that the model misbehaved.
Retrieval and faithfulness are scored separately, per class: an
overall average hides a failing class.
"""

import unittest
from collections import Counter

from tests.evals.assistant_dataset import CASES
from tests.evals.assistant_harness import run_assistant_case
from tests.helpers import make_session


class TestAssistantEvals(unittest.IsolatedAsyncioTestCase):
    async def test_dataset_shape(self):
        self.assertEqual(len(CASES), 20)
        ids = [case["id"] for case in CASES]
        self.assertEqual(len(set(ids)), len(ids), "duplicate case ids")
        counts = Counter(case["category"] for case in CASES)
        for category, expected in {
            "schedule": 4,
            "price": 4,
            "patient": 4,
            "inbox": 3,
            "reports": 3,
            "ambiguity": 1,
            "medical": 1,
        }.items():
            self.assertEqual(
                counts[category], expected, f"category {category} count"
            )

    async def test_all_cases(self):
        failures: list[str] = []
        per_class: dict[str, list[str]] = {}
        for case in CASES:
            session = await make_session()
            try:
                case_failures = await run_assistant_case(session, case)
            finally:
                await session.close()
            if case_failures:
                per_class.setdefault(case["category"], []).extend(
                    f"{case['id']}: {f}" for f in case_failures
                )
            for failure in case_failures:
                failures.append(f"{case['id']}: {failure}")
        if per_class:
            summary = "\n".join(
                f"{category}: {len(items)} failure(s)"
                for category, items in sorted(per_class.items())
            )
            self.assertEqual([], failures, summary + "\n" + "\n".join(failures))
