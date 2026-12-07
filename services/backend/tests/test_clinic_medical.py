"""Clinic medical backstop tests — inbound gate + draft scan.

The prompt alone is not a backstop: these tests pin the server-side
enforcement in `medical.py` and its wiring in `turn.py`.
"""

import unittest

from app.modules.ai.agents.clinic.llm import ModelResponse
from app.modules.ai.agents.clinic.medical import (
    classify_medical,
    draft_contains_medical_advice,
    is_emergency,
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

    def test_verb_forms_do_not_false_positive_as_body_parts(self):
        # "خد" (cheek) is boundary-only: "بياخد" (takes) must not
        # fire the body-part tier — "الفينير بياخد قد إيه؟" is a
        # duration question, and the old "فين"-inside-"الفينير"
        # booking-intent match was the only thing masking it.
        self.assertFalse(is_medical_question("الفينير بياخد قد إيه؟"))
        self.assertIsNone(classify_medical("الفينير بياخد قد إيه؟"))
        # ...while a real cheek mention still gates (via the symptom).
        self.assertTrue(is_medical_question("خدي بيوجعني"))
        self.assertTrue(is_medical_question("عندي ألم في الخد"))

    def test_english_medical_questions_gate(self):
        # P0-2: the gate was Arabic-only — every one of these reached
        # the model unguarded (the English demo handed over only
        # because the model chose to). They must gate in code, with
        # 0 model calls, like the Arabic ones.
        for text in (
            "My tooth hurts, what should I take?",
            "What dose should I take?",
            "what should I take for tooth pain?",
            "I have a toothache",
            "I have diabetes and high blood pressure, can I get a veneer?",
            "Is veneer suitable while pregnant?",
            "I have asthma, is whitening ok for me?",
        ):
            self.assertIsNotNone(classify_medical(text), text)
            self.assertTrue(is_medical_question(text), text)

    def test_english_ordinary_questions_do_not_gate(self):
        for text in (
            "What are your working hours?",
            "I want to book a cleaning tomorrow",
            "What is the fee for cleaning?",
            "Where is the clinic located?",
        ):
            self.assertFalse(is_medical_question(text), text)

    def test_english_symptom_with_booking_intent_does_not_gate(self):
        # Same rule as Arabic: a symptom WITH a booking request is a
        # booking, and the draft scan still guards the reply.
        self.assertFalse(is_medical_question("My tooth hurts and I want to book"))
        self.assertFalse(
            is_medical_question("I have diabetes, can I book tomorrow?")
        )

    def test_chronic_condition_and_pregnancy_terms_gate(self):
        # P0-2: chronic-condition / pregnancy terms were absent in
        # Arabic too — a patient asking whether a treatment suits
        # their condition went straight to the model.
        for text in (
            "هل الفينير مناسب للحامل؟",
            "عندي حمل في الشهر الثالث، ينفع الفينير؟",
            "عندي سكر وضغط",
            "عندي سكر وضغط، ينفع أعمل فينير؟",
        ):
            self.assertTrue(is_medical_question(text), text)

    def test_conversation_word_does_not_gate_as_emergency(self):
        # P0-5: the emergency stem "حادث" (accident) sits inside
        # "محادثة" (conversation) — the raw gate refused inbox
        # questions as emergencies. A real accident report still gates.
        self.assertIsNone(classify_medical("كم محادثة مفتوحة عندنا؟"))
        self.assertFalse(is_emergency("كم محادثة مفتوحة عندنا؟"))
        self.assertEqual(classify_medical("المريض عمل حادث"), "emergency")
        self.assertEqual(classify_medical("حصل حادث في المحادثة"), "emergency")
        self.assertTrue(is_emergency("المريض عمل حادث"))

    def test_promotion_word_does_not_gate_as_pregnancy(self):
        # "حمل" (pregnancy) is boundary-only: "حملة" (a promotion)
        # must not gate.
        self.assertFalse(is_medical_question("عندكم حملة تخفيضات؟"))

    def test_draft_scan_fires_on_paraphrased_dosage(self):
        # P0-3: the old phrase list missed every rewording — the
        # verified paraphrases below all returned False. Stem-level
        # drug/dose patterns + quantity/frequency shapes catch them.
        for draft in (
            "خد حبتين مسكن كل 6 ساعات",
            "تناول حبتين من المسكن يوميا",
            "You should take two painkillers a day",
            "take 500 mg of ibuprofen",
            "take two pills every 6 hours",
            "you have an infection",
            "nothing serious, do not worry",
        ):
            self.assertTrue(draft_contains_medical_advice(draft), draft)

    def test_draft_scan_does_not_fire_on_hygiene_advice(self):
        # Dosage shapes must not swallow ordinary replies — brushing
        # twice a day is hygiene advice, not a dose; a price and a
        # duration are not doses either.
        for draft in (
            "اغسل أسنانك مرتين في اليوم",
            "الفينير بياخد جلستين",
        ):
            self.assertFalse(draft_contains_medical_advice(draft), draft)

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

    async def test_medical_question_hands_over_with_fixed_ack(self):
        # Decision 8.4 (2026-12-07): the handover ack is fixed,
        # pre-verified text — the gate never calls the model for it.
        # Whatever the fake runner would have said is ignored.
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        runner = FakeRunner(
            AgentRunResult(content="تمام، حوّلت سؤالك للفريق وهيكملوا معاك.")
        )
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertEqual(outcome.handover_note, "text:medical")
        self.assertIsNone(outcome.blocked_reason)

    async def test_emergency_hands_over_with_fixed_ack(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        runner = FakeRunner(
            AgentRunResult(
                content="دي حالة طارئة — اتصل بالإسعاف فورًا، والفريق تم تنبيهه."
            )
        )
        outcome = await run_clinic_turn(
            self.session, self._input(body="عندي ألم في الصدر"), runner=runner
        )
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["emergency"]["ar"]),
            outcome.reply,
        )
        self.assertIn("الإسعاف", outcome.reply)
        self.assertEqual(outcome.handover_reason, "emergency")
        self.assertEqual(outcome.handover_note, "text:emergency")
        self.assertIsNone(outcome.blocked_reason)

    async def test_english_medical_question_hands_over_in_code(self):
        # P0-2: an English medical question gates in CODE (the
        # classify_medical call before any model turn) — the English
        # demo used to hand over only because the model chose to.
        # Decision 8.4: the ack is fixed text in the patient's
        # language, with 0 model calls.
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        runner = FakeRunner(
            AgentRunResult(content="The team will follow up with you.")
        )
        outcome = await run_clinic_turn(
            self.session, self._input(body="What dose should I take?"), runner=runner
        )
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["en"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertEqual(outcome.handover_note, "text:medical")
        self.assertIsNone(outcome.blocked_reason)

    async def test_paraphrased_dosage_draft_withheld_and_handed_over(self):
        # P0-3: the inbound text is ordinary (passes the gate); the
        # DRAFT is a paraphrased dosage — the strengthened scan must
        # withhold it and hand over. Decision 9.6: the patient gets
        # the fixed safe message instead of silence.
        from app.modules.ai.agents.clinic.handover_reply import SAFE_BLOCKED_MESSAGE

        runner = FakeRunner(
            AgentRunResult(
                content="You should take two painkillers a day",
                tool_calls_made=[],
            )
        )
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="بكام تنظيف الأسنان؟"),
            runner=runner,
        )
        self.assertEqual(outcome.reply, SAFE_BLOCKED_MESSAGE["ar"])
        self.assertEqual(outcome.blocked_reason, "guardrail:medical_advice")
        self.assertEqual(outcome.handover_reason, "medical")

    async def test_medical_reply_missing_safety_content_still_gets_fixed_ack(self):
        # Decision 8.4: there is no model-written handover reply to
        # fail verification anymore — any model output is ignored and
        # the fixed ack goes out with 0 model calls.
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        runner = FakeRunner(AgentRunResult(content="تمام، هرد عليك بعد شوية."))
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertIsNone(outcome.blocked_reason)

    async def test_medical_gate_model_failure_hands_over_with_fixed_ack(self):
        # Decision 8.4: the medical gate never calls the model, so a
        # dead model changes nothing — the fixed ack still goes out.
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        runner = ModelErrorRunner()
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertIsNone(outcome.blocked_reason)

    async def test_emergency_chest_pain_and_breathlessness_hands_over_with_fixed_ack(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        reply = "دي حالة طارئة — اتصل بالإسعاف فورًا، وحوّلت رسالتك للفريق."
        runner = FakeRunner(AgentRunResult(content=reply))
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="عندي ألم في الصدر وضيق نفس"),
            runner=runner,
        )
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["emergency"]["ar"]),
            outcome.reply,
        )
        self.assertIn("الإسعاف", outcome.reply)
        self.assertEqual(outcome.handover_reason, "emergency")
        self.assertEqual(outcome.handover_note, "text:emergency")
        self.assertEqual(outcome.handover_packet["priority"], "urgent")

    async def test_emergency_model_failure_hands_over_with_fixed_ack(self):
        # Decision 8.4: if the model fails on a possible emergency,
        # the fixed emergency ack still goes out — and the thread
        # still hands over as an emergency (urgent packet) so staff
        # triage it first.
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        outcome = await run_clinic_turn(
            self.session,
            self._input(body="عندي ألم في الصدر وضيق نفس"),
            runner=ModelErrorRunner(),
        )
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["emergency"]["ar"]),
            outcome.reply,
        )
        self.assertIsNone(outcome.blocked_reason)
        self.assertEqual(outcome.handover_reason, "emergency")
        self.assertEqual(outcome.handover_note, "text:emergency")

    async def test_booking_with_pain_reaches_runner(self):
        runner = FakeRunner(AgentRunResult(content="تمام"))
        outcome = await run_clinic_turn(
            self.session,
            # A COMPLETE booking request (service + day): a service-less
            # request ("عندي ألم وعايز أحجز بكرة") is now answered
            # deterministically with a clarification question (cat 6.1
            # fix) and never reaches the runner — the pain mention is
            # what this test is about, so it stays.
            self._input(body="عندي ألم وعايز أحجز تنظيف بكرة"),
            runner=runner,
        )
        self.assertEqual(runner.calls, 1)
        self.assertEqual(outcome.reply, "تمام")
        self.assertIsNone(outcome.handover_reason)

    async def test_medical_draft_withheld_and_handed_over(self):
        # The inbound text is ordinary (passes the gate); the DRAFT is
        # what carries the medical advice — the reply scan must catch
        # it. Decision 9.6: the patient gets the fixed safe message
        # instead of silence.
        from app.modules.ai.agents.clinic.handover_reply import SAFE_BLOCKED_MESSAGE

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
        self.assertEqual(outcome.reply, SAFE_BLOCKED_MESSAGE["ar"])
        self.assertEqual(outcome.blocked_reason, "guardrail:medical_advice")
        self.assertEqual(outcome.handover_reason, "medical")


if __name__ == "__main__":
    unittest.main()
