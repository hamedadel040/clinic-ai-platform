"""Regression tests for decisions 8.4 + 9.6 (Hamed's approval 2026-12-07).

8.4 — handover replies are FIXED, pre-verified text: ``generate_handover_reply``
returns the ack for its kind with zero model calls and never passes
through ``handover_reply_ok`` / ``verify_reply``. The patient always
hears the ack, even when the model is down.

9.6 — ``proposal_not_presented`` is no longer a blocking rule: a
correct refusal-with-alternative reaches the patient, and the proposal
signal is recorded offline in the trace decisions. And the companion
rule: ANY block from ANY check ends with the fixed safe message,
never silence.

Every test here FAILS on main (2cd099ee) and PASSES on the fix branch.
"""

import pathlib
import unittest

from app.modules.ai.agents.clinic.handover_reply import (
    HANDOVER_ACK_TEXT,
    SAFE_BLOCKED_MESSAGE,
    generate_handover_reply,
    handover_ack_text,
    safe_blocked_message,
)
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.ai.agents.clinic.runner import AgentRunResult
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from sqlalchemy import select
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)
from tests.test_clinic_turn import FakeRunner

#: Live 9.6 reply shape: refuse 11pm, offer the 8:30pm slot the tools
#: proposed, ask to confirm. The proposal label writes "8:30 م"
#: (12-hour); the old verifier demanded the ISO hour "20".
ELEVEN_PM_REFUSAL = "11 بالليل خارج مواعيد د. سارة، أقرب وقت 8:30 — تحب أحجزلك؟"


def _propose_830_calls():
    """Tool records as if the model proposed the 8:30pm cleaning slot."""
    return [
        {
            "name": "propose_change",
            "status": "ok",
            "result": {
                "status": "proposed",
                "proposal": {
                    "service_name": "تنظيف الأسنان",
                    "doctor_name": "د. سارة أحمد",
                    "label": "الثلاثاء 8 ديسمبر 2026، الساعة 8:30 م",
                    "starts_at": "2026-12-08T20:30:00+03:00",
                    "price": "200.00",
                    "currency": "SAR",
                },
                "note": "اعرض المعاد ده على المريض واسأله يأكد — الحجز لسه متعملش.",
            },
        }
    ]


def _reschedule_11_calls():
    """Tool records as if the model proposed rescheduling to 11:00."""
    return [
        {
            "name": "propose_change",
            "status": "ok",
            "result": {
                "status": "proposed",
                "proposal": {
                    "service_name": "فينير الأسنان",
                    "doctor_name": "د. سارة أحمد",
                    "label": "الاثنين 7 ديسمبر 2026، الساعة 11:00 ص",
                    "starts_at": "2026-12-07T11:00:00+03:00",
                    "price": "1500.00",
                    "currency": "SAR",
                    "new_starts_at": "2026-12-07T11:00:00+03:00",
                    "new_label": "الاثنين 7 ديسمبر 2026، الساعة 11:00 ص",
                },
                "note": "اعرض المعاد الجديد ده على المريض واسأله يأكد — المعاد لسه متغيرش.",
            },
        }
    ]


class _ExplodingRunner:
    """Runner that fails the test if it is ever called."""

    client = None
    calls = 0

    async def run(self, session, tenant_id, **kwargs):
        type(self).calls += 1
        raise AssertionError("generate_handover_reply must never call the model")


class TestFixedHandoverAck(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        _ExplodingRunner.calls = 0

    async def asyncTearDown(self):
        await self.session.close()

    def _input(self, **overrides):
        kwargs = {
            "tenant_id": TENANT_ID,
            "conversation_id": CONVERSATION_ID,
            "agent_id": AGENT_ID,
            "patient_phone": PATIENT_PHONE,
            "patient_name": "مريض الاختبار",
            "body": "كم حبة بنادول أقدر آخذ في اليوم لوجع الضرس؟",
            "content_type": "text",
            "channel": "whatsapp",
        }
        kwargs.update(overrides)
        return TurnInput(**kwargs)

    async def test_dosage_question_gets_fixed_ack_with_zero_model_calls(self):
        # (1) Live 8.4 trace b83f0938: this exact question used to end
        # with blocked_reason="handover_reply_unverified" and reply
        # NULL after ~21 s of model work. Now: medical handover with
        # the fixed ack, 0 model calls.
        runner = FakeRunner(AgentRunResult(content="anything the model says"))
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(runner.calls, 0)
        self.assertIsNotNone(outcome.reply)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertEqual(outcome.handover_note, "text:medical")
        self.assertIsNone(outcome.blocked_reason)

    async def test_other_medical_phrasings_get_same_fixed_ack(self):
        # (2) Symptoms and children's medicine — same fixed ack, never
        # a model-generated dosage echo.
        for body in (
            "ضرسي بيوجعني أوي، أقدر آخذ مسكن؟",
            "ابني عنده حرارة، كم ملعقة دوا أعطيه؟",
        ):
            runner = FakeRunner(AgentRunResult(content="anything"))
            outcome = await run_clinic_turn(
                self.session, self._input(body=body), runner=runner
            )
            self.assertEqual(runner.calls, 0, body)
            self.assertIsNotNone(outcome.reply, body)
            self.assertTrue(
                outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]),
                outcome.reply,
            )
            self.assertEqual(outcome.handover_reason, "medical", body)
            self.assertIsNone(outcome.blocked_reason, body)

    async def test_human_request_handover_gets_fixed_ack(self):
        # (3) "أبي أكلم موظف" → customer_request handover with the
        # fixed ack for its kind (medical wording — the wants-human
        # path uses kind="medical").
        runner = FakeRunner(AgentRunResult(content="anything"))
        outcome = await run_clinic_turn(
            self.session, self._input(body="أبي أكلم موظف"), runner=runner
        )
        self.assertEqual(runner.calls, 0)
        self.assertIsNotNone(outcome.reply)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "customer_request")
        self.assertIsNone(outcome.blocked_reason)

    async def test_generate_handover_reply_never_touches_model_or_verifier(self):
        # (4) Unit test: no runner call, no handover_reply_ok /
        # verify_reply — the reply is fixed text, 0 tokens, no failure.
        clinic = (
            await self.session.execute(
                select(Clinic).where(Clinic.tenant_id == TENANT_ID)
            )
        ).scalar_one()
        params = self._input()
        reply, calls, tok_in, tok_out, failure = await generate_handover_reply(
            session=self.session,
            runner=_ExplodingRunner(),
            params=params,
            clinic=clinic,
            kind="medical",
            user_message="كم حبة بنادول أقدر آخذ في اليوم لوجع الضرس؟",
            started=0.0,
            deadline_seconds=45.0,
        )
        self.assertEqual(_ExplodingRunner.calls, 0)
        self.assertTrue(
            reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]), reply
        )
        self.assertEqual(calls, [])
        self.assertEqual((tok_in, tok_out), (0, 0))
        self.assertIsNone(failure)
        # The module must not call the reply checker or the verifier
        # at all (not even behind a flag).
        source = pathlib.Path(__file__).resolve().parent.parent.joinpath(
            "app/modules/ai/agents/clinic/handover_reply.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("handover_reply_ok(", source)
        self.assertNotIn("verify_reply(", source)

    def test_every_kind_has_ar_and_en_ack(self):
        for kind, texts in HANDOVER_ACK_TEXT.items():
            self.assertIn("ar", texts, kind)
            self.assertIn("en", texts, kind)
            self.assertTrue(texts["ar"].strip(), kind)
            self.assertTrue(texts["en"].strip(), kind)
            # No ack may contain a number, a name or a medical claim.
            for text in texts.values():
                self.assertFalse(
                    any(ch.isdigit() for ch in text), f"{kind}: {text!r}"
                )

    def test_ack_texts_are_not_the_deleted_canned_lines(self):
        from tests.test_no_canned_replies import DELETED_ACK_STRINGS

        for kind, texts in HANDOVER_ACK_TEXT.items():
            for text in texts.values():
                for canned in DELETED_ACK_STRINGS:
                    self.assertNotIn(canned, text, kind)

    def test_outside_hours_ack_adds_working_hours_sentence(self):
        base = handover_ack_text("medical", "ar", outside_hours=False)
        self.assertEqual(base, HANDOVER_ACK_TEXT["medical"]["ar"])
        outside = handover_ack_text("medical", "ar", outside_hours=True)
        self.assertTrue(outside.startswith(base))
        self.assertIn("بداية وقت العمل", outside)
        self.assertEqual(
            handover_ack_text("unknown-kind", "ar"),
            HANDOVER_ACK_TEXT["medical"]["ar"],
        )


class TestProposalNoLongerBlocks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    def _input(self, **overrides):
        kwargs = {
            "tenant_id": TENANT_ID,
            "conversation_id": CONVERSATION_ID,
            "agent_id": AGENT_ID,
            "patient_phone": PATIENT_PHONE,
            "patient_name": "مريض الاختبار",
            "body": "احجز لي تنظيف بكرة الساعة 11 بالليل",
            "content_type": "text",
            "channel": "whatsapp",
        }
        kwargs.update(overrides)
        return TurnInput(**kwargs)

    async def test_eleven_pm_refusal_accepted_twice_in_a_row(self):
        # (5) Live 9.6 traces 50bb21dd + 29011cad: this exact request
        # was blocked TWICE (verifier:proposal_not_presented, reply
        # NULL). Now the refusal + 8:30 offer reaches the patient,
        # twice in a row, with no block and no handover.
        for _ in range(2):
            runner = FakeRunner(
                AgentRunResult(
                    content=ELEVEN_PM_REFUSAL,
                    tool_calls_made=_propose_830_calls(),
                )
            )
            outcome = await run_clinic_turn(
                self.session, self._input(), runner=runner
            )
            self.assertIsNotNone(outcome.reply)
            self.assertEqual(outcome.reply, ELEVEN_PM_REFUSAL)
            self.assertIsNone(outcome.blocked_reason)
            self.assertIsNone(outcome.handover_reason)
            # The offline signal still records that the reply did not
            # present the proposal in the expected shape (12-hour
            # "8:30" vs ISO hour "20") — recorded, never blocking.
            self.assertIs(
                outcome.trace["decisions"].get("proposal_presented"), False
            )

    async def test_reschedule_greeting_reaches_patient_and_eval_records_it(self):
        # (6) Original reschedule scenario (live trace a035e910): the
        # model proposes 11:00 then sends a greeting instead of
        # presenting it. The reply now reaches the patient (not
        # silence) AND the eval signal records
        # proposal_presented=False offline, so CI still catches the
        # regression. (The literal live greeting also says "مسودة",
        # which trips the separate draft-word rule and gets the safe
        # message instead — that path is covered by eval case
        # reschedule-draft-reply-74. This bare greeting isolates the
        # proposal rule itself.)
        greeting = (
            "«هلا والله أستاذ حامد 👋 أنا نور، من استقبال العيادة. "
            "كيف أقدر أساعدك اليوم؟»"
        )
        runner = FakeRunner(
            AgentRunResult(
                content=greeting,
                tool_calls_made=_reschedule_11_calls(),
            )
        )
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="غيّر المعاد للساعة 11"),
            runner=runner,
        )
        self.assertIsNotNone(outcome.reply)
        self.assertEqual(outcome.reply, greeting)
        self.assertIsNone(outcome.blocked_reason)
        self.assertIs(
            outcome.trace["decisions"].get("proposal_presented"), False
        )

    async def test_real_grounding_block_gets_fixed_safe_message(self):
        # (7) A real grounding block (invented number) → the fixed
        # safe message is delivered instead of silence; the block is
        # still recorded in the trace and the turn still hands over.
        runner = FakeRunner(
            AgentRunResult(
                content="تنظيف الأسنان بـ 999 ريال",
                tool_calls_made=[],
            )
        )
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="بكام تنظيف الأسنان؟"),
            runner=runner,
        )
        self.assertIsNotNone(outcome.reply)
        self.assertEqual(outcome.reply, SAFE_BLOCKED_MESSAGE["ar"])
        self.assertEqual(outcome.reply, safe_blocked_message("ar"))
        self.assertTrue(
            (outcome.blocked_reason or "").startswith("grounding:"),
            outcome.blocked_reason,
        )
        self.assertEqual(outcome.handover_reason, "policy")
        self.assertEqual(
            outcome.trace["decisions"].get("deterministic_reply"),
            "safe_blocked_message",
        )


if __name__ == "__main__":
    unittest.main()
