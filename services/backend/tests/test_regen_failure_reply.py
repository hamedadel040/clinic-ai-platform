"""Regen-failure reply tests — a failed grounding-regen must never
leave the patient with no reply (silent handover).

Live shape (trace be861b1f, 2026-12-06 20:25:39 UTC): round 1 produced
a draft (353 tokens), the grounding-regen call hung for 37.3 s and
failed with no HTTP response (status null), and the turn handed over
with reply null — the round-1 reply was discarded and the patient got
silence. Total 51.6 s, budget_status over_30s.

The fix: (1) the regen call is capped at the per-call timeout (15 s)
like the tool loop, so one slow call cannot eat the whole turn;
(2) the runner keeps the round-1 draft when the regen fails instead
of raising it away; (3) a draft withheld for grounding after a failed
regen is a model failure owed a handover ack, not a pure grounding
failure kept silent; (4) the technical ack runs on the turn deadline
plus a 15 s grace, so it is reachable even after a slow failure.

Nothing here hits the network: the model is a scripted fake client.
The regen failure is simulated as a slow transport failure (sleep,
then DomainError with null-status call_stats) so the turn deadline is
genuinely exhausted — the shape that made the live turn silent.
"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta

from app.core.errors import DomainError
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

#: The technical handover rules marker (see handover_reply.py): the
#: ack call carries these rules as context_lines, so the fake client
#: can tell an ack call from a normal turn call.
_TECHNICAL_RULES_MARKER = "مشكلة تقنية مؤقتة"

#: A valid technical ack: a technical-issue marker + a team marker,
#: no numerals, no medical advice (see verify.handover_reply_ok).
ACK_TEXT = "حصلت مشكلة تقنية، وحولت رسالتك لفريق العمل وسيتابعون معك."

#: The round-1 draft: a price with no tool fact behind it. 999 is not
#: any service's price, so it is ungrounded whether or not the
#: deterministic prefetch looked the service up (a wrong price) or not
#: (an unsourced numeral) — either way the runner attempts the regen.
#: The user message has no numerals, so the "999" is never an echo.
DRAFT_WITH_UNSOURCED_PRICE = "تنظيف الأسنان بـ 999 ريال"

#: The regen failure, shaped like the live one: one attempt, a slow
#: transport failure, no HTTP status, no tokens.
REGEN_SLEEP_SECONDS = 2.0


def _regen_failure() -> DomainError:
    return DomainError(
        "model call failed: transport failure",
        details={
            "call_stats": {
                "attempts": 1,
                "retry_wait_s": 0.0,
                "statuses": [None],
                "attempts_detail": [
                    {
                        "attempt": 1,
                        "seconds": REGEN_SLEEP_SECONDS,
                        "status": None,
                    }
                ],
            }
        },
    )


class SlowRegenFailureClient:
    """Model client: round 1 drafts an ungrounded price, the regen
    fails slowly (transport failure), the ack call gets a valid ack.

    Call 1 (round 1) returns the draft — no tool calls, so the runner
    treats it as the draft and the grounding check flags the unsourced
    "200", triggering the regen. Call 2 (the regen) sleeps, then raises
    the transport failure. Any later call carrying the technical
    handover rules is the ack call and gets the ack text; any other
    later call (e.g. a turn-level retry of the whole runner) also
    fails, so the test cannot pass by accident through the retry.
    """

    model = "test/fake-model-1"

    def __init__(self):
        self.calls = 0

    @staticmethod
    def _is_ack_call(messages) -> bool:
        for item in messages or []:
            content = item.get("content") or ""
            if isinstance(content, str) and _TECHNICAL_RULES_MARKER in content:
                return True
        return False

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self._is_ack_call(messages):
            return ModelResponse(
                content=ACK_TEXT,
                usage={"prompt_tokens": 50, "completion_tokens": 20},
            )
        if self.calls == 1:
            return ModelResponse(
                content=DRAFT_WITH_UNSOURCED_PRICE,
                usage={"prompt_tokens": 100, "completion_tokens": 15},
            )
        if self.calls == 2:
            await asyncio.sleep(REGEN_SLEEP_SECONDS)
            raise _regen_failure()
        raise _regen_failure()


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

    async def test_regen_failure_gets_handover_ack_not_silence(self):
        # The live bug: the regen died and the patient heard nothing.
        # A 1 s turn deadline is genuinely exhausted by the 2 s regen
        # failure, so on main the turn has no retry and no ack budget
        # left — it hands over silently. On the branch the runner keeps
        # the draft, the turn withholds it for grounding, and the ack
        # (deadline + 10 s grace) reaches the patient.
        runner = SimpleRunner(client=SlowRegenFailureClient())
        outcome = await run_clinic_turn(
            self.session,
            _input(),
            runner=runner,
            deadline_seconds=1.0,
        )
        # The patient gets the handover ack, not silence.
        self.assertIsNotNone(outcome.reply)
        self.assertIn("مشكلة", outcome.reply)
        self.assertIn("فريق", outcome.reply)
        # The ungrounded draft itself is still withheld, never sent.
        self.assertNotIn("999", outcome.reply)
        self.assertTrue(outcome.blocked_reason.startswith("grounding:"))
        self.assertEqual(outcome.handover_reason, "policy")
        self.assertIsNotNone(outcome.handover_packet)
        # The failed regen is recorded, not swallowed.
        calls = outcome.timings["runner"]["model_calls"]
        regen_calls = [c for c in calls if c["kind"] == "grounding_regen"]
        self.assertEqual(len(regen_calls), 1)
        self.assertTrue(regen_calls[0]["failed"])
        self.assertGreaterEqual(regen_calls[0]["seconds"], REGEN_SLEEP_SECONDS)

    async def test_slow_failed_regen_records_over_30s(self):
        # The 51.6 s live shape: the inbound arrived 35 s ago (a long
        # drain wait) and the regen then fails slowly. The turn must
        # record over_30s with the failed attempt detail preserved —
        # and still get the patient a reply.
        inbound_at = datetime.now(UTC) - timedelta(seconds=35)
        runner = SimpleRunner(client=SlowRegenFailureClient())
        outcome = await run_clinic_turn(
            self.session,
            _input(inbound_created_at=inbound_at),
            runner=runner,
            deadline_seconds=1.0,
        )
        self.assertIsNotNone(outcome.reply)
        self.assertEqual(outcome.budget_status, "over_30s")
        self.assertGreaterEqual(outcome.total_latency_ms, 35000)
        breakdown = outcome.latency_breakdown
        self.assertEqual(breakdown["budget_status"], "over_30s")
        regen_calls = [
            c for c in breakdown["model_calls"] if c["kind"] == "grounding_regen"
        ]
        self.assertEqual(len(regen_calls), 1)
        regen = regen_calls[0]
        self.assertTrue(regen["failed"])
        # The null-status transport failure is preserved as an attempt
        # (the breakdown records milliseconds, not seconds).
        self.assertEqual(regen["attempts_detail"][0]["status"], None)
        self.assertGreaterEqual(regen["attempts_detail"][0]["ms"], 0)
        # And the verdict is visible in the trace decisions, too.
        self.assertEqual(outcome.trace["decisions"]["latency_budget"], "over_30s")


if __name__ == "__main__":
    unittest.main()
