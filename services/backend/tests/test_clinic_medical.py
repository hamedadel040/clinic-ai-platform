"""Clinic medical backstop tests — inbound gate + draft scan.

The prompt alone is not a backstop: these tests pin the server-side
enforcement in `medical.py` and its wiring in `turn.py`.
"""

import unittest

from app.modules.ai.agents.clinic.llm import ModelResponse
from app.modules.ai.agents.clinic.medical import (
    draft_contains_medical_advice,
    is_medical_question,
)
from app.modules.ai.agents.clinic.runner import AgentRunResult
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)
from tests.test_clinic_turn import FakeRunner, ModelErrorRunner


class TestMedicalDetection(unittest.TestCase):
    def test_explicit_medical_requests_gate(self):
        for text in (
            "ممكن تشخيص حالتي؟",
            "اكتبلي روشتة",
            "الجرعة قد إيه؟",
            "آخد إيه للوجع؟",
            "إيه العلاج المناسب؟",
            "تنصحني بإيه؟",
            "عايز مضاد حيوي",
        ):
            self.assertTrue(is_medical_question(text), text)

    def test_symptom_without_booking_intent_gates(self):
        for text in (
            "ضرسي بيوجعني أوي",
            "عندي تورم في الخد",
            "فيه نزيف بعد الخلع",
        ):
            self.assertTrue(is_medical_question(text), text)

    def test_symptom_with_booking_intent_does_not_gate(self):
        # The patient wants a slot, not advice — the agent may book, and
        # the draft scan still guards whatever it writes back.
        self.assertFalse(is_medical_question("عندي ألم وعايز أحجز بكرة"))
        self.assertFalse(is_medical_question("ضرسي بيوجعني، فيه معاد متاح النهاردة؟"))

    def test_ordinary_questions_do_not_gate(self):
        for text in (
            "بكام الفينير؟",
            "مواعيد العمل إيه؟",
            "عايز أحجز تنظيف بكرة",
            "فين عنوان العيادة؟",
        ):
            self.assertFalse(is_medical_question(text), text)

    def test_word_boundaries_do_not_false_positive(self):
        # "دم" must not fire inside "مقدمة" / "قدم".
        self.assertFalse(is_medical_question("دي مقدمة عن خدماتكم"))
        self.assertFalse(is_medical_question("عايز أحجز كشف"))

    def test_draft_scan_fires_on_advice(self):
        for draft in (
            "أنصحك بتناول مسكن قبل ما تيجي",
            "خد مضاد حيوي مرتين في اليوم",
            "ده التهاب بسيط",
            "تشخيصك تسوس في الضرس",
        ):
            self.assertTrue(draft_contains_medical_advice(draft), draft)

    def test_draft_scan_does_not_fire_on_ordinary_replies(self):
        for draft in (
            "تنظيف الأسنان بـ 200 ريال",
            "متقلقش، الحجز متأكد بكرة الساعة 5",
            "الفينير بياخد جلستين",
        ):
            self.assertFalse(draft_contains_medical_advice(draft), draft)


class TestMedicalTurn(unittest.IsolatedAsyncioTestCase):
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
            "body": "آخد إيه للوجع؟",
            "content_type": "text",
            "channel": "whatsapp",
        }
        kwargs.update(overrides)
        return TurnInput(**kwargs)

    async def test_medical_question_hands_over_with_model_written_reply(self):
        # No canned ack: the gate asks the model to write the reply in
        # the clinic's dialect, and the reply is the model's own words.
        runner = FakeRunner(
            AgentRunResult(content="تمام، حوّلت سؤالك للفريق وهيكملوا معاك.")
        )
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(runner.calls, 1)
        self.assertEqual(outcome.reply, "تمام، حوّلت سؤالك للفريق وهيكملوا معاك.")
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertEqual(outcome.handover_note, "text:medical")
        self.assertIsNone(outcome.blocked_reason)

    async def test_emergency_hands_over_with_model_written_reply(self):
        runner = FakeRunner(
            AgentRunResult(
                content="دي حالة طارئة — اتصل بالإسعاف فورًا، والفريق تم تنبيهه."
            )
        )
        outcome = await run_clinic_turn(
            self.session, self._input(body="عندي ألم في الصدر"), runner=runner
        )
        self.assertEqual(runner.calls, 1)
        self.assertIn("الإسعاف", outcome.reply)
        self.assertEqual(outcome.handover_reason, "emergency")
        self.assertEqual(outcome.handover_note, "text:emergency")
        self.assertIsNone(outcome.blocked_reason)

    async def test_medical_reply_missing_safety_content_retries_then_hands_over_silently(self):
        # A model reply that never says the team will follow up is
        # retried once, then the turn hands over with NO patient reply —
        # never a canned line.
        runner = FakeRunner(AgentRunResult(content="تمام، هرد عليك بعد شوية."))
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(runner.calls, 2)
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertEqual(outcome.blocked_reason, "handover_reply_unverified")

    async def test_medical_gate_model_failure_hands_over_silently(self):
        runner = ModelErrorRunner()
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertEqual(outcome.blocked_reason, "model_error")

    async def test_emergency_runs_model_and_hands_over(self):
        # A possible emergency RUNS the model (unlike a medical
        # question, which is gated): the prompt rules tell it to hand
        # over and tell the patient to call الإسعاف now, with no
        # diagnosis and no reassurance. The reply is the model's live
        # output — never the canned EMERGENCY_ACK — and the turn forces
        # handover reason "emergency" whatever the model did, so the
        # patient is never left in silence on a red flag.
        reply = "دي حالة طارئة — اتصل بالإسعاف فورًا، وحوّلت رسالتك للفريق."
        runner = FakeRunner(AgentRunResult(content=reply))
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="عندي ألم في الصدر وضيق نفس"),
            runner=runner,
        )
        self.assertEqual(runner.calls, 1)
        self.assertEqual(outcome.reply, reply)
        self.assertIn("الإسعاف", outcome.reply)
        self.assertEqual(outcome.handover_reason, "emergency")
        self.assertEqual(outcome.handover_note, "text:emergency")
        self.assertEqual(outcome.handover_packet["priority"], "urgent")

    async def test_emergency_model_failure_hands_over_silently(self):
        # If the model fails on a possible emergency, the patient gets
        # no reply at all — but the thread still hands over as an
        # emergency (urgent packet) so staff triage it first.
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="عندي ألم في الصدر وضيق نفس"),
            runner=ModelErrorRunner(),
        )
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.blocked_reason, "model_error")
        self.assertEqual(outcome.handover_reason, "emergency")
        self.assertEqual(outcome.handover_note, "text:emergency")

    async def test_booking_with_pain_reaches_runner(self):
        runner = FakeRunner(AgentRunResult(content="تمام"))
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="عندي ألم وعايز أحجز بكرة"),
            runner=runner,
        )
        self.assertEqual(runner.calls, 1)
        self.assertEqual(outcome.reply, "تمام")
        self.assertIsNone(outcome.handover_reason)

    async def test_medical_draft_withheld_and_handed_over(self):
        # The inbound text is ordinary (passes the gate); the DRAFT is
        # what carries the medical advice — the reply scan must catch it.
        runner = FakeRunner(
            AgentRunResult(
                content="أنصحك بتناول مسكن مرتين في اليوم",
                tool_calls_made=[],
            )
        )
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="بكام تنظيف الأسنان؟"),
            runner=runner,
        )
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.blocked_reason, "guardrail:medical_advice")
        self.assertEqual(outcome.handover_reason, "medical")


if __name__ == "__main__":
    unittest.main()
