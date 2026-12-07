"""No-regen failure reply tests — a withheld draft must never leave
the patient with no reply (silent handover).

Live shape (trace be861b1f, 2026-12-06 20:25:39 UTC): round 1 produced
a draft (353 tokens), the grounding-regen call hung for 37.3 s and
failed with no HTTP response (status null), and the turn handed over
with reply null — the round-1 reply was discarded and the patient got
silence. Total 51.6 s, budget_status over_30s.

The regen is DELETED (2026-12-07, regen root-cause fix): there is no
second model call to hang or fail. A wrong first draft is withheld by
the coordinator and the patient gets the fixed safe message (decision
9.6 companion rule), never silence — with exactly one model call.
These tests pin that: the ungrounded draft never reaches the patient,
the reply is never None, and no ``grounding_regen`` round exists.

Nothing here hits the network: the model is a scripted fake client.
"""

import unittest
from datetime import UTC, datetime, timedelta

from app.modules.ai.agents.clinic.handover_reply import safe_blocked_message
from app.modules.ai.agents.clinic.llm import ModelResponse
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)

#: The round-1 draft: a price with no tool fact behind it. 999 is not
#: any service's price, so it is ungrounded whether or not the
#: deterministic prefetch looked the service up (a wrong price) or not
#: (an unsourced numeral). The user message has no numerals, so the
#: "999" is never an echo.
DRAFT_WITH_UNSOURCED_PRICE = "تنظيف الأسنان بـ 999 ريال"


class OneDraftClient:
    """Model client: round 1 drafts an ungrounded price, and that is
    the only call. Any second call would be the deleted regen — raise
    so a regression fails loudly instead of silently costing a call.
    """

    model = "test/fake-model-1"

    def __init__(self):
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls > 1:
            raise AssertionError("second model call — the deleted regen is back")
        return ModelResponse(
            content=DRAFT_WITH_UNSOURCED_PRICE,
            usage={"prompt_tokens": 100, "completion_tokens": 15},
        )


def _input(**overrides):
    kwargs = {
        "tenant_id": TENANT_ID,
        "conversation_id": CONVERSATION_ID,
        "agent_id": AGENT_ID,
        "patient_phone": PATIENT_PHONE,
        "patient_name": "مريض الاختبار",
        "body": "بكام تنظيف الأسنان؟",
        "content_type": "text",
        "channel": "whatsapp",
    }
    kwargs.update(overrides)
    return TurnInput(**kwargs)


class TestRegenFailureReply(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_withheld_draft_gets_safe_message_not_silence(self):
        # The live bug, post-deletion: the round-1 draft is ungrounded
        # and the turn has a 1 s deadline. No regen exists to burn the
        # budget — the coordinator withholds the draft and the patient
        # gets the fixed safe message, not silence.
        client = OneDraftClient()
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            _input(),
            runner=runner,
            deadline_seconds=1.0,
        )
        self.assertEqual(client.calls, 1)
        # The patient gets the fixed safe message, not silence.
        self.assertIsNotNone(outcome.reply)
        self.assertEqual(outcome.reply, safe_blocked_message("ar"))
        # The ungrounded draft itself is still withheld, never sent.
        self.assertNotIn("999", outcome.reply)
        self.assertTrue(outcome.blocked_reason.startswith("grounding:"))
        self.assertEqual(outcome.handover_reason, "policy")
        self.assertIsNotNone(outcome.handover_packet)
        # No regen round exists: no call of that kind, no evidence.
        calls = outcome.timings["runner"]["model_calls"]
        regen_calls = [c for c in calls if c["kind"] == "grounding_regen"]
        self.assertEqual(regen_calls, [])
        self.assertNotIn("grounding_regen", outcome.trace["decisions"])

    async def test_slow_turn_still_records_over_30s(self):
        # The 51.6 s live shape: the inbound arrived 35 s ago (a long
        # drain wait). The turn must record over_30s — and still get
        # the patient a reply, with no regen round.
        inbound_at = datetime.now(UTC) - timedelta(seconds=35)
        client = OneDraftClient()
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            _input(inbound_created_at=inbound_at),
            runner=runner,
            deadline_seconds=1.0,
        )
        self.assertEqual(client.calls, 1)
        self.assertIsNotNone(outcome.reply)
        self.assertEqual(outcome.reply, safe_blocked_message("ar"))
        self.assertEqual(outcome.budget_status, "over_30s")
        self.assertGreaterEqual(outcome.total_latency_ms, 35000)
        breakdown = outcome.latency_breakdown
        self.assertEqual(breakdown["budget_status"], "over_30s")
        regen_calls = [
            c for c in breakdown["model_calls"] if c["kind"] == "grounding_regen"
        ]
        self.assertEqual(regen_calls, [])
        # And the verdict is visible in the trace decisions, too.
        self.assertEqual(outcome.trace["decisions"]["latency_budget"], "over_30s")


if __name__ == "__main__":
    unittest.main()
