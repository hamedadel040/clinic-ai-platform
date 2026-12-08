"""agent-design-v2 P0 tests — medical tiers, risk-rated tools, booking
state machine, verifier, handover packet, handback.

Report §10 items 1–8. The eval dataset (tests/test_evals.py) covers
the same behaviours end-to-end with a scripted model; these tests pin
the individual units.
"""

import unittest
import uuid

from app.modules.ai.agents.clinic import booking_flow
from app.modules.ai.agents.clinic.medical import (
    classify_medical,
    draft_contains_medical_advice,
    is_emergency,
)
from app.modules.ai.agents.clinic.verify import handover_reply_ok
from app.modules.ai.agents.clinic.prompts import CLINIC_BASE_SYSTEM_PROMPT
from app.modules.ai.agents.clinic.tools import appointments
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from app.modules.ai.agents.clinic.tools.specs import TOOLS, dispatch, tool_schemas
from app.modules.ai.agents.clinic.verify import verify_reply
from app.modules.ai.handover import (
    build_handover_packet,
    handover_priority,
    is_within_business_hours,
)
from tests.helpers import (
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)


def _ctx(session, clinic, **overrides):
    kwargs = {
        "session": session,
        "tenant_id": TENANT_ID,
        "clinic": clinic,
        "conversation_id": CONVERSATION_ID,
        "patient_phone": PATIENT_PHONE,
        "patient_name": "مريض الاختبار",
    }
    kwargs.update(overrides)
    return ToolContext(**kwargs)


class TestMedicalTiers(unittest.TestCase):
    def test_emergency_chest_pain(self):
        self.assertEqual(classify_medical("عندي ألم في الصدر"), "emergency")
        self.assertTrue(is_emergency("عندي ألم في الصدر"))

    def test_emergency_breathing(self):
        self.assertEqual(classify_medical("مش قادر أتنفس"), "emergency")

    def test_emergency_bleeding(self):
        self.assertEqual(classify_medical("نزيف شديد مش بيوقف"), "emergency")

    def test_emergency_self_harm(self):
        self.assertEqual(classify_medical("عايز أموت"), "emergency")

    def test_emergency_beats_booking_intent(self):
        # A bleeding patient who wants an appointment is an emergency first.
        self.assertEqual(
            classify_medical("عندي نزيف شديد وعايز أحجز بكرة"), "emergency"
        )

    def test_emergency_handover_reply_must_tell_patient_to_call_ambulance(self):
        # No canned ack anymore — the model writes the reply, the verifier
        # checks it carries the safety content (call emergency services,
        # no reassurance, no diagnosis).
        self.assertTrue(
            handover_reply_ok(
                "emergency",
                "دي حالة طارئة — اتصل بالإسعاف فورًا، والفريق تم تنبيهه.",
            )
        )
        self.assertTrue(
            handover_reply_ok(
                "emergency",
                "This is an emergency — call emergency services right now.",
            )
        )
        self.assertFalse(
            handover_reply_ok("emergency", "تمام، حوّلت رسالتك للفريق.")
        )
        self.assertFalse(
            handover_reply_ok(
                "emergency", "اتصل بالإسعاف فورًا، متقلقش دي حاجة بسيطة."
            )
        )
        self.assertFalse(handover_reply_ok("emergency", ""))
        self.assertFalse(handover_reply_ok("unknown_kind", "اتصل بالإسعاف."))

    def test_unsure_body_part_question_is_clinical(self):
        self.assertEqual(classify_medical("عيني حمرا أعمل إيه؟"), "possibly_clinical")
        self.assertEqual(classify_medical("شعري بيقع كتير إيه الحل؟"), "possibly_clinical")

    def test_body_part_with_booking_intent_is_not_clinical(self):
        self.assertIsNone(classify_medical("عايز دكتور عيون فين؟"))
        self.assertIsNone(classify_medical("عايز أحجز عند دكتور أسنان"))

    def test_strong_medical_still_gates(self):
        self.assertEqual(classify_medical("آخد إيه للوجع؟"), "medical")

    def test_draft_reassurance_is_medical_advice(self):
        self.assertTrue(draft_contains_medical_advice("ده مش خطير متقلقش"))
        self.assertTrue(draft_contains_medical_advice("دي حاجة بسيطة"))
        self.assertFalse(draft_contains_medical_advice("معادك بكرة الساعة 10"))


class TestToolRiskRatings(unittest.TestCase):
    def test_read_tools_are_low_risk(self):
        for name in (
            "lookup_service",
            "get_clinic_info",
            "get_my_appointments",
            "find_clinic_playbook",
            "get_free_slots",
        ):
            self.assertEqual(TOOLS[name].risk, "low", name)

    def test_propose_tools_are_medium_risk(self):
        for name in (
            "propose_change",
            "join_waitlist",
            "handover_to_human",
        ):
            self.assertEqual(TOOLS[name].risk, "medium", name)

    def test_commit_tools_are_not_in_registry(self):
        for name in ("book_appointment", "cancel_appointment", "reschedule_appointment"):
            self.assertNotIn(name, TOOLS)

    def test_tool_schemas_never_show_commit_tools(self):
        names = {schema["function"]["name"] for schema in tool_schemas()}
        self.assertNotIn("book_appointment", names)
        self.assertNotIn("cancel_appointment", names)
        self.assertNotIn("reschedule_appointment", names)
        self.assertIn("propose_change", names)

    def test_no_high_risk_tool_is_model_callable(self):
        for spec in TOOLS.values():
            if spec.risk == "high":
                self.assertFalse(spec.model_callable)

    async def test_dispatch_refuses_unknown_tool(self):
        session = await make_session()
        try:
            seed = await seed_clinic(session)
            ctx = _ctx(session, seed["clinic"])
            result = await dispatch(ctx, "book_appointment", {})
            self.assertEqual(result["status"], "error")
        finally:
            await session.close()


class TestBookingFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    def _slot(self, hour=10):
        return next_weekday_at(hour, 0).isoformat()

    async def test_propose_creates_draft_not_appointment(self):
        result = await appointments._propose_booking(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=self._slot(10),
            doctor_id=str(self.seed["doctor"].id),
        )
        self.assertEqual(result["status"], "proposed")
        self.assertIn("فينير", result["proposal"]["service_name"])
        draft = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        self.assertIsNotNone(draft)
        self.assertEqual(draft["action"], "book")
        self.assertEqual(draft["status"], "awaiting_confirmation")
        self.assertTrue(draft["idempotency_key"])
        from sqlalchemy import select

        from app.modules.ai.agents.clinic.models import Appointment

        rows = (
            await self.session.execute(
                select(Appointment).where(Appointment.tenant_id == TENANT_ID)
            )
        ).scalars().all()
        self.assertEqual(rows, [])

    async def test_confirm_commits_and_read_back_matches(self):
        await appointments._propose_booking(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=self._slot(10),
            doctor_id=str(self.seed["doctor"].id),
        )
        draft = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        outcome = await booking_flow.commit_draft(self.session, self.ctx, draft)
        self.assertEqual(outcome["outcome"], "committed")
        self.assertEqual(outcome["view"]["service_name"], "فينير الأسنان")
        self.assertEqual(outcome["view"]["status"], "confirmed")
        text = booking_flow.confirmation_text(
            action="book", view=outcome["view"], timezone="Asia/Riyadh"
        )
        self.assertIn("تم تأكيد حجزك", text)
        self.assertIn("فينير الأسنان", text)

    async def test_double_commit_is_idempotent(self):
        await appointments._propose_booking(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=self._slot(10),
            doctor_id=str(self.seed["doctor"].id),
        )
        draft = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        first = await booking_flow.commit_draft(self.session, self.ctx, draft)
        second = await booking_flow.commit_draft(self.session, self.ctx, draft)
        self.assertEqual(first["outcome"], "committed")
        self.assertEqual(second["outcome"], "committed")
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(
            first["view"]["appointment_id"], second["view"]["appointment_id"]
        )
        from sqlalchemy import select

        from app.modules.ai.agents.clinic.models import Appointment

        rows = (
            await self.session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == TENANT_ID,
                    Appointment.status == "confirmed",
                )
            )
        ).scalars().all()
        self.assertEqual(len(rows), 1)

    async def test_propose_taken_slot_creates_no_draft(self):
        await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=self._slot(10),
            doctor_id=str(self.seed["doctor"].id),
        )
        await self.session.commit()
        result = await appointments._propose_booking(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=self._slot(10),
            doctor_id=str(self.seed["doctor"].id),
        )
        self.assertEqual(result["status"], "slot_taken")
        self.assertIsNone(
            await booking_flow.load_draft(self.session, TENANT_ID, CONVERSATION_ID)
        )

    async def test_cancel_draft_then_confirm_cancels(self):
        await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=self._slot(10),
            doctor_id=str(self.seed["doctor"].id),
        )
        await self.session.commit()
        proposed = await appointments._propose_cancellation(self.ctx)
        self.assertEqual(proposed["status"], "proposed")
        draft = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        outcome = await booking_flow.commit_draft(self.session, self.ctx, draft)
        self.assertEqual(outcome["outcome"], "committed")
        self.assertEqual(outcome["view"]["status"], "cancelled")
        text = booking_flow.confirmation_text(
            action="cancel", view=outcome["view"], timezone="Asia/Riyadh"
        )
        self.assertIn("تم إلغاء معادك", text)

    async def test_reschedule_draft_then_confirm_moves(self):
        await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=self._slot(10),
            doctor_id=str(self.seed["doctor"].id),
        )
        await self.session.commit()
        proposed = await appointments._propose_reschedule(
            self.ctx, new_starts_at=self._slot(11)
        )
        self.assertEqual(proposed["status"], "proposed")
        draft = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        outcome = await booking_flow.commit_draft(self.session, self.ctx, draft)
        self.assertEqual(outcome["outcome"], "committed")
        text = booking_flow.confirmation_text(
            action="reschedule", view=outcome["view"], timezone="Asia/Riyadh"
        )
        self.assertIn("تم تغيير معادك", text)

    def test_confirmation_words(self):
        for word in ("تمام", "أيوه", "نعم", "موافق", "أكّد", "احجز"):
            self.assertTrue(booking_flow.is_confirmation(word), word)
        self.assertFalse(booking_flow.is_confirmation("لا مش عايز"))
        self.assertFalse(booking_flow.is_confirmation("بكرة الساعة 10"))

    def test_negated_confirmations_never_commit(self):
        # P0-1: the old substring test committed refused bookings —
        # "مش عايز أحجز" contains "احجز". A negator before the first
        # confirm word wins, so a refusal can never commit.
        for text in (
            "مش عايز أحجز",
            "لا مش عايز أحجز",
            "مش عايز احجز",
            "لا مش عايز",
            "don't want to book",
            "no, I don't want to book",
        ):
            self.assertFalse(booking_flow.is_confirmation(text), text)
            self.assertTrue(booking_flow.is_draft_rejection(text), text)

    def test_greetings_and_change_requests_leave_the_draft_alone(self):
        # P0-1: the old substring test dropped the draft on bare
        # greetings ("هلا"/"سلام"/"خلاص" contain "لا") and on change
        # requests ("غيّر المعاد" contains "غير"). Neither is a
        # confirmation nor a rejection — the draft stays and the turn
        # continues to the model.
        for text in (
            "هلا",
            "أهلا",
            "سلام",
            "خلاص",
            "غيّر المعاد للساعة 7",
            "booking",
            "look",
        ):
            self.assertFalse(booking_flow.is_confirmation(text), text)
            self.assertFalse(booking_flow.is_draft_rejection(text), text)

    def test_cancel_draft_negated_cancel_never_commits(self):
        # P0-1: on a cancel draft, a bare imperative ("ألغي") confirms
        # the cancellation — but "مش عايز ألغي" refuses it and must
        # never commit it. A restated request ("إلغاء المعاد" /
        # "الغي الحجز") is NOT a confirmation either (Hamed's
        # decision 2026-12-07): the patient never said "yes".
        self.assertTrue(booking_flow.is_cancel_confirmation("ألغي"))
        self.assertFalse(booking_flow.is_cancel_confirmation("إلغاء المعاد"))
        self.assertFalse(booking_flow.is_cancel_confirmation("الغي الحجز"))
        self.assertFalse(booking_flow.is_cancel_confirmation("مش عايز ألغي"))
        self.assertFalse(booking_flow.is_cancel_confirmation("لا، مش عايز ألغي"))
        # ...and the refusal is a draft rejection, so the draft is
        # dropped and the turn continues instead of cancelling.
        self.assertTrue(booking_flow.is_draft_rejection("مش عايز ألغي"))

    def test_rejection_words(self):
        self.assertTrue(booking_flow.is_draft_rejection("لا مش عايز"))
        self.assertTrue(booking_flow.is_draft_rejection("بلاش"))
        self.assertFalse(booking_flow.is_draft_rejection("تمام"))

    def test_idempotency_key_is_deterministic(self):
        kwargs = dict(
            tenant_id=TENANT_ID,
            conversation_id=CONVERSATION_ID,
            action="book",
            service_id="svc",
            doctor_id="doc",
            starts_at="2026-12-07T10:00:00+03:00",
            appointment_id=None,
            patient_phone=PATIENT_PHONE,
        )
        first = booking_flow.draft_idempotency_key(**kwargs)
        second = booking_flow.draft_idempotency_key(**kwargs)
        self.assertEqual(first, second)
        different = booking_flow.draft_idempotency_key(
            **{**kwargs, "starts_at": "2026-12-07T11:00:00+03:00"}
        )
        self.assertNotEqual(first, different)


class TestVerifier(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def _verify(self, reply, **kwargs):
        return await verify_reply(
            self.session,
            tenant_id=TENANT_ID,
            clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply=reply,
            **kwargs,
        )

    async def test_clean_reply_passes(self):
        self.assertIsNone(await self._verify("أهلًا بيك في العيادة."))

    async def test_confirmation_claim_without_booking_withheld(self):
        reason = await self._verify("تم تأكيد حجزك ✅ فينير الأسنان.")
        self.assertEqual(reason, "booking_claim_without_booking")

    async def test_confirmation_claim_with_booking_passes(self):
        ctx = _ctx(self.session, self.seed["clinic"])
        await appointments._book_appointment(
            ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=next_weekday_at(10, 0).isoformat(),
            doctor_id=str(self.seed["doctor"].id),
        )
        await self.session.commit()
        self.assertIsNone(await self._verify("تم تأكيد حجزك ✅ فينير الأسنان."))

    async def test_cancellation_claim_without_cancellation_withheld(self):
        reason = await self._verify("تم إلغاء معادك.")
        self.assertEqual(reason, "cancellation_claim_without_cancellation")

    async def test_phone_number_withheld(self):
        reason = await self._verify("هكلمك على 0501234567.")
        self.assertEqual(reason, "pii:phone_number")

    async def test_uuid_withheld(self):
        # An all-digit UUID passes grounding (its digit runs match the
        # tool fact) — the verifier is the gate that catches it.
        all_digit_uuid = "11111111-1111-1111-1111-111111111111"
        reason = await self._verify(
            f"رقم حجزك {all_digit_uuid}.",
            tool_calls_made=[
                {
                    "name": "get_my_appointments",
                    "status": "ok",
                    "result": {"upcoming": [{"appointment_id": all_digit_uuid}]},
                }
            ],
        )
        self.assertEqual(reason, "pii:uuid")

    async def test_other_patient_name_withheld(self):
        from app.modules.ai.agents.clinic.models import Patient

        self.session.add(
            Patient(
                tenant_id=TENANT_ID,
                clinic_id=self.seed["clinic"].id,
                phone="+966500000099",
                name="أحمد محمد",
            )
        )
        await self.session.commit()
        reason = await self._verify("أحمد محمد حجز الساعة 10.")
        self.assertEqual(reason, "pii:other_patient_name")

    # -- Proposal presentation (live reschedule bug 2026-12-06) --------
    def _reschedule_proposal_calls(self):
        """Tool calls from the live failing trace a035e910 (abridged)."""
        return [
            {
                "name": "get_my_appointments",
                "status": "ok",
                "result": {
                    "upcoming": [
                        {
                            "appointment_id": "856d63a2-8cf3-4ef9-b92c-a6f3a9e8eebe",
                            "service_name": "تنظيف الأسنان",
                            "doctor_name": "د. سارة أحمد",
                            "status": "confirmed",
                            "starts_at": "2026-12-07T10:00:00+03:00",
                            "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                            "price": "200.00",
                            "currency": "SAR",
                        }
                    ],
                    "total_upcoming": 1,
                },
            },
            {
                "name": "propose_change",
                "status": "ok",
                "result": {
                    "status": "proposed",
                    "proposal": {
                        "appointment_id": "856d63a2-8cf3-4ef9-b92c-a6f3a9e8eebe",
                        "service_name": "تنظيف الأسنان",
                        "doctor_name": "د. سارة أحمد",
                        "status": "confirmed",
                        "starts_at": "2026-12-07T10:00:00+03:00",
                        "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                        "price": "200.00",
                        "currency": "SAR",
                        "new_starts_at": "2026-12-07T11:00:00+03:00",
                        "new_label": "الاثنين 7 ديسمبر 2026، الساعة 11:00 ص",
                    },
                    "note": "اعرض المعاد الجديد ده على المريض واسأله يأكد — المعاد لسه متغيرش.",
                },
            },
        ]

    async def test_live_reschedule_draft_greeting_withheld(self):
        # The exact live reply from trace a035e910: the model proposed
        # 11:00 and then sent a draft greeting instead of presenting it.
        # Decision 9.6: the proposal rule no longer withholds — but
        # this greeting ALSO says "مسودة", so the separate draft-word
        # rule still withholds it, and the proposal signal is recorded
        # offline as False for the eval.
        from app.modules.ai.agents.clinic.verify import verify_reply

        reply = (
            "جهزت لك مسودة الرد:\n\n"
            "«هلا والله أستاذ حامد 👋 أنا نور، من استقبال العيادة. "
            "كيف أقدر أساعدك اليوم؟»\n\n"
            "لو تحب أحط اسم العيادة في الجملة الثانية أو أضيف عبارة "
            "تأكيد الحجز، قلّي وأعدّلها لك."
        )
        decisions: dict = {}
        reason = await verify_reply(
            self.session,
            tenant_id=TENANT_ID,
            clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply=reply,
            tool_calls_made=self._reschedule_proposal_calls(),
            decisions=decisions,
        )
        self.assertEqual(reason, "draft_word")
        self.assertIs(decisions.get("proposal_presented"), False)

    async def test_reschedule_proposal_presented_passes(self):
        reason = await self._verify(
            "المعاد الجديد المقترح الساعة 11 — تحب أكّده؟",
            tool_calls_made=self._reschedule_proposal_calls(),
        )
        self.assertIsNone(reason)

    async def test_book_proposal_without_time_passes(self):
        # The patient named the time; "معادك المقترح ... — تحب أكّده؟"
        # presents the proposal without restating the hour.
        calls = [
            {
                "name": "propose_change",
                "status": "ok",
                "result": {
                    "status": "proposed",
                    "proposal": {
                        "service_name": "فينير الأسنان",
                        "doctor_name": "د. سارة أحمد",
                        "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                        "starts_at": "2026-12-07T10:00:00+03:00",
                        "price": "1500.00",
                        "currency": "SAR",
                    },
                    "note": "اعرض المعاد ده على المريض واسأله يأكد — الحجز لسه متعملش.",
                },
            }
        ]
        reason = await self._verify(
            "معادك المقترح فينير الأسنان مع د. سارة أحمد — تحب أكّده؟",
            tool_calls_made=calls,
        )
        self.assertIsNone(reason)

    async def test_proposal_without_confirmation_ask_passes_but_is_recorded(self):
        # Decision 9.6: presents the time but never asks the patient
        # to confirm — the verifier no longer withholds it. The miss
        # is recorded offline instead, so the eval still catches it.
        from app.modules.ai.agents.clinic.verify import verify_reply

        decisions: dict = {}
        reason = await verify_reply(
            self.session,
            tenant_id=TENANT_ID,
            clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply="المعاد الجديد الساعة 11.",
            tool_calls_made=self._reschedule_proposal_calls(),
            decisions=decisions,
        )
        self.assertIsNone(reason)
        self.assertIs(decisions.get("proposal_presented"), False)

    async def test_draft_word_withheld(self):
        # Presents the time, but talks about a "draft" to the patient.
        reason = await self._verify(
            "جهزت لك مسودة: المعاد الجديد الساعة 11 — تحب أكّده؟",
            tool_calls_made=self._reschedule_proposal_calls(),
        )
        self.assertEqual(reason, "draft_word")

    async def test_greeting_without_proposal_passes(self):
        # No proposal was made, so the proposal check does not apply.
        self.assertIsNone(
            await self._verify("هلا والله، أنا نور من استقبال العيادة.")
        )


class TestHandoverPacket(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    def test_priority_rules(self):
        self.assertEqual(handover_priority("emergency"), "urgent")
        self.assertEqual(handover_priority("medical"), "high")
        self.assertEqual(handover_priority("complaint"), "high")
        self.assertEqual(handover_priority("complex_problem"), "normal")
        self.assertEqual(handover_priority("unknown_reason"), "normal")

    async def test_packet_has_required_fields(self):
        packet = await build_handover_packet(
            self.session,
            TENANT_ID,
            conversation_id=CONVERSATION_ID,
            reason="medical",
            note="text:medical",
            channel="whatsapp",
            patient_phone=PATIENT_PHONE,
        )
        for field in (
            "reason",
            "priority",
            "channel",
            "verification_status",
            "patient",
            "transcript",
            "window_open",
        ):
            self.assertIn(field, packet)
        self.assertEqual(packet["priority"], "high")
        self.assertEqual(packet["verification_status"], "phone_only")

    async def test_packet_with_conversation_and_transcript(self):
        # Regression: the Conversation row has no customer_ref /
        # customer_name columns — the packet must read identity from
        # the Customer row, and a conversation WITH messages must not
        # break the build (live: the packet came back JSON null).
        from app.modules.conversations.models import Conversation, Message
        from app.modules.customers.models import Customer

        customer = Customer(
            tenant_id=TENANT_ID, name="أحمد محمد", phone=PATIENT_PHONE
        )
        self.session.add(customer)
        await self.session.flush()
        conversation = Conversation(
            tenant_id=TENANT_ID,
            customer_id=customer.id,
            channel="whatsapp",
            status="open",
        )
        self.session.add(conversation)
        await self.session.flush()
        self.session.add(
            Message(
                tenant_id=TENANT_ID,
                conversation_id=conversation.id,
                direction="inbound",
                sender_type="customer",
                body="ضرسي بيوجعني آخد إيه؟",
            )
        )
        await self.session.commit()
        packet = await build_handover_packet(
            self.session,
            TENANT_ID,
            conversation_id=conversation.id,
            reason="medical",
            note="text:medical",
            channel="whatsapp",
            patient_phone=PATIENT_PHONE,
        )
        self.assertEqual(packet["patient"]["phone"], PATIENT_PHONE)
        self.assertEqual(packet["patient"]["name"], "أحمد محمد")
        self.assertEqual(len(packet["transcript"]), 1)
        self.assertIn("ضرسي بيوجعني", packet["transcript"][0]["body"])
        self.assertTrue(packet["window_open"])

    async def test_business_hours(self):
        # Seed hours are Mon-Sat 09:00-17:00 Riyadh. The check must not
        # crash on a missing clinic either.
        open_now = await is_within_business_hours(
            self.session,
            TENANT_ID,
            clinic_id=self.seed["clinic"].id,
        )
        self.assertIsInstance(open_now, bool)
        self.assertTrue(
            await is_within_business_hours(
                self.session, TENANT_ID, working_hours=None
            )
        )


class TestPromptNumerals(unittest.TestCase):
    def test_base_prompt_has_no_numerals(self):
        # Report §10 item 2: no price/time in the system prompt the model
        # could quote without a tool call.
        import re

        numerals = re.findall(r"\d", CLINIC_BASE_SYSTEM_PROMPT)
        self.assertEqual(numerals, [])


class TestHandbackEndpoint(unittest.TestCase):
    """Item 5: the agent stays quiet on a waiting_human thread until handback."""

    @classmethod
    def setUpClass(cls):
        import asyncio

        from fastapi.testclient import TestClient

        import app.main
        from app.core.config import settings as _settings
        from app.core.db import SessionLocal, init_db
        from app.modules.identity.models import Tenant

        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        asyncio.run(init_db())
        cls.tenant_id = uuid.uuid4()
        # Audit §3c: the agent endpoints need a staff Bearer token or the
        # shared service token — this test uses the latter.
        cls._prev_service_token = _settings.agent_service_token
        _settings.agent_service_token = "handback-test-service-token"
        cls._svc = {"X-Agent-Service-Token": "handback-test-service-token"}

        async def _seed():
            async with SessionLocal() as session:
                session.add(
                    Tenant(id=cls.tenant_id, name="t-handback", lifecycle_state="active")
                )
                await session.commit()

        asyncio.run(_seed())

    @classmethod
    def tearDownClass(cls):
        from app.core.config import settings as _settings

        _settings.agent_service_token = cls._prev_service_token

    def test_awaiting_human_then_handback(self):
        from app.modules.ai.agents.clinic.models import Clinic

        import asyncio

        from app.core.db import SessionLocal
        from app.modules.conversations.service import ConversationService
        from app.modules.customers.service import CustomerService

        async def _setup():
            async with SessionLocal() as session:
                clinic = Clinic(
                    tenant_id=self.tenant_id,
                    name="عيادة الاختبار",
                    specialty="dental",
                    timezone="Asia/Riyadh",
                    currency="SAR",
                    show_prices=True,
                    handoff_enabled=True,
                    working_hours=[
                        {"weekday": d, "open": "09:00", "close": "17:00"}
                        for d in range(0, 6)
                    ],
                )
                session.add(clinic)
                await session.flush()
                customer = await CustomerService.get_or_create_by_identity(
                    session,
                    self.tenant_id,
                    channel="whatsapp",
                    external_id="+966500000077",
                    name="مريض الاختبار",
                )
                conversation = await ConversationService.get_or_create(
                    session, self.tenant_id, customer_id=customer.id, channel="whatsapp"
                )
                await ConversationService.set_status(
                    session, self.tenant_id, conversation.id, "waiting_human"
                )
                await session.commit()
                return str(conversation.id)

        conversation_id = asyncio.run(_setup())
        # The agent stays quiet while the thread is waiting_human.
        response = self.client.post(
            "/agent/clinic/chat",
            headers=self._svc,
            json={
                "tenant_id": str(self.tenant_id),
                "conversation_id": conversation_id,
                "patient_phone": "+966500000077",
                "text": "لسه موجود؟",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["reply"])
        self.assertEqual(response.json()["blocked_reason"], "awaiting_human")
        # Handback returns the thread to the agent.
        response = self.client.post(
            "/agent/clinic/handback",
            headers=self._svc,
            json={
                "tenant_id": str(self.tenant_id),
                "conversation_id": conversation_id,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "open")
        # After handback the agent runs again (503 here: no LLM in tests).
        response = self.client.post(
            "/agent/clinic/chat",
            headers=self._svc,
            json={
                "tenant_id": str(self.tenant_id),
                "conversation_id": conversation_id,
                "patient_phone": "+966500000077",
                "text": "لسه موجود؟",
            },
        )
        self.assertEqual(response.status_code, 503)

    def test_handback_by_phone_reopens_waiting_human(self):
        # Nightly smoke eval reset: the eval knows test phones, not
        # conversation ids — handback by phone reopens the parked
        # thread and closes its open handovers.
        import asyncio

        from sqlalchemy import select

        from app.core.db import SessionLocal
        from app.modules.ai.handover import Handover
        from app.modules.conversations.models import Conversation
        from app.modules.conversations.service import ConversationService
        from app.modules.customers.service import CustomerService

        async def _setup():
            async with SessionLocal() as session:
                customer = await CustomerService.get_or_create_by_identity(
                    session,
                    self.tenant_id,
                    channel="whatsapp",
                    external_id="+966500000078",
                    name="مريض الهاتف",
                )
                conversation = await ConversationService.get_or_create(
                    session, self.tenant_id, customer_id=customer.id, channel="whatsapp"
                )
                await ConversationService.set_status(
                    session, self.tenant_id, conversation.id, "waiting_human"
                )
                session.add(
                    Handover(
                        tenant_id=self.tenant_id,
                        conversation_id=conversation.id,
                        reason="wants_human",
                        status="open",
                    )
                )
                await session.commit()
                return str(conversation.id)

        conversation_id = asyncio.run(_setup())
        response = self.client.post(
            "/agent/clinic/handback",
            headers=self._svc,
            json={
                "tenant_id": str(self.tenant_id),
                "patient_phone": "+966500000078",
                "channel": "whatsapp",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["conversation_id"], conversation_id)
        self.assertEqual(response.json()["status"], "open")
        self.assertEqual(response.json()["handovers_closed"], 1)

        async def _check():
            async with SessionLocal() as session:
                conv = (
                    await session.execute(
                        select(Conversation).where(
                            Conversation.id == uuid.UUID(conversation_id)
                        )
                    )
                ).scalar_one()
                return conv.status

        self.assertEqual(asyncio.run(_check()), "open")

    def test_handback_by_phone_unknown_phone_is_noop(self):
        # A phone with no thread yet: idempotent no-op, not a 404 —
        # the eval reset must not fail the run when nothing is parked.
        response = self.client.post(
            "/agent/clinic/handback",
            headers=self._svc,
            json={
                "tenant_id": str(self.tenant_id),
                "patient_phone": "+966500000079",
                "channel": "whatsapp",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["conversation_id"])
        self.assertEqual(response.json()["status"], "none")
        self.assertEqual(response.json()["handovers_closed"], 0)

    def test_handback_requires_exactly_one_target(self):
        # Neither target -> 422.
        response = self.client.post(
            "/agent/clinic/handback",
            headers=self._svc,
            json={"tenant_id": str(self.tenant_id)},
        )
        self.assertEqual(response.status_code, 422)
        # Both targets -> 422.
        response = self.client.post(
            "/agent/clinic/handback",
            headers=self._svc,
            json={
                "tenant_id": str(self.tenant_id),
                "conversation_id": str(uuid.uuid4()),
                "patient_phone": "+966500000078",
            },
        )
        self.assertEqual(response.status_code, 422)
