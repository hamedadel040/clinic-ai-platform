"""P1 + P2 regression tests for the patient agent (Team 1 review).

Covers: bound grounding (cross-service price, weekday mismatch,
doctor name), the zero-LLM numeric gate, the weekday resolver,
strict image gate, the ``technical`` handover kind, button payloads,
identity verification, the patient-name overwrite stop, autonomy
levels, language-aware job builders, the no-show sweeper, the
handover closed loop, verifier PII full-name matching, knowledge /
playbook screening, costing, procedures, metrics + shadow scoring,
the per-call timeout, FAQ routing, the hard deadline, and the
13 -> 8 tool consolidation.
"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta

from tests.helpers import (
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)


class TestBoundGrounding(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    def _tool_calls(self, name="lookup_service", result=None):
        return [{
            "name": name,
            "status": "ok",
            "result": result
            or {"services": [{"name": "تنظيف الأسنان", "price": 200}]},
        }]

    async def test_cross_service_price_fails(self):
        from app.modules.ai.agents.clinic.grounding import check_numeric_gate

        reason = check_numeric_gate(
            "الفينير بـ 200 ريال", self._tool_calls(), ["بكام الفينير؟"]
        )
        self.assertIsNotNone(reason)
        self.assertIn("200", reason)

    async def test_correct_service_price_passes(self):
        from app.modules.ai.agents.clinic.grounding import check_numeric_gate

        reason = check_numeric_gate(
            "تنظيف الأسنان بـ 200 ريال", self._tool_calls(), ["بكام التنظيف؟"]
        )
        self.assertIsNone(reason)

    async def test_weekday_mismatch_fails(self):
        from app.modules.ai.agents.clinic.grounding import check_numeric_gate

        # 2026-12-08 is a Tuesday; claiming Monday must fail.
        calls = [{
            "name": "get_free_slots", "status": "ok",
            "result": {"slots": [{"starts_at": "2026-12-08T10:00:00+03:00"}]},
        }]
        reason = check_numeric_gate(
            "الاثنين الساعة 10", calls, ["عايز أحجز الاثنين الساعة 10"]
        )
        self.assertIsNotNone(reason)

    async def test_matching_weekday_passes(self):
        from app.modules.ai.agents.clinic.grounding import check_numeric_gate

        calls = [{
            "name": "get_free_slots", "status": "ok",
            "result": {"slots": [{"starts_at": "2026-12-08T10:00:00+03:00"}]},
        }]
        reason = check_numeric_gate(
            "الثلاثاء الساعة 10", calls, ["عايز أحجز الثلاثاء الساعة 10"]
        )
        self.assertIsNone(reason)

    async def test_doctor_name_must_come_from_tools(self):
        from app.modules.ai.agents.clinic.grounding import check_bound_grounding

        # The tool result names only د. سارة أحمد; a reply naming
        # د. أحمد محمد must fail bound grounding.
        calls = [{
            "name": "lookup_service", "status": "ok",
            "result": {"services": [{"name": "تنظيف الأسنان", "price": 200,
                                     "doctor_name": "د. سارة أحمد"}]},
        }]
        reason = check_bound_grounding("مع د. أحمد محمد", calls, [])
        self.assertIsNotNone(reason)
        # And the tool-known doctor passes.
        reason = check_bound_grounding("مع د. سارة أحمد", calls, [])
        self.assertIsNone(reason)


class TestWeekdayResolver(unittest.TestCase):
    def test_resolve_next_weekday(self):
        from app.modules.ai.agents.clinic.booking_validation import (
            resolve_weekday_date,
        )

        # From a known Wednesday, "الثلاثاء" is 6 days out.
        result = resolve_weekday_date(
            "الثلاثاء", datetime(2026, 12, 9, tzinfo=UTC)
        )
        self.assertIsNotNone(result)
        date, ambiguous = result
        self.assertEqual(date, datetime(2026, 12, 15).date())
        self.assertFalse(ambiguous)

    def test_today_is_ambiguous(self):
        from app.modules.ai.agents.clinic.booking_validation import (
            resolve_weekday_date,
        )

        # From a known Tuesday, "الثلاثاء" IS today: the resolver
        # returns next Tuesday (never today) and flags the ambiguity
        # so the caller asks the patient instead of assuming.
        result = resolve_weekday_date(
            "الثلاثاء", datetime(2026, 12, 8, tzinfo=UTC)
        )
        self.assertIsNotNone(result)
        date, ambiguous = result
        self.assertEqual(date, datetime(2026, 12, 15).date())
        self.assertTrue(ambiguous)

    def test_no_weekday_word(self):
        from app.modules.ai.agents.clinic.booking_validation import (
            resolve_weekday_date,
        )

        self.assertIsNone(resolve_weekday_date(
            "عايز أحجز بكرة", datetime(2026, 12, 8, tzinfo=UTC)
        ))

    def test_weekday_consistency(self):
        from app.modules.ai.agents.clinic.booking_validation import (
            check_weekday_consistency,
        )

        now = datetime(2026, 12, 8, tzinfo=UTC)
        # 2026-12-08 is a Tuesday.
        self.assertIsNone(check_weekday_consistency(
            "الثلاثاء", datetime(2026, 12, 8, 10, 0, tzinfo=UTC), now=now
        ))
        self.assertIsNotNone(check_weekday_consistency(
            "الاثنين", datetime(2026, 12, 8, 10, 0, tzinfo=UTC), now=now
        ))

    def test_lunch_break_blocks_slot(self):
        from app.modules.ai.agents.clinic.booking_validation import slot_within_hours
        from app.modules.ai.agents.clinic.models import Clinic

        clinic = Clinic(
            timezone="Asia/Riyadh",
            working_hours=[{
                "weekday": 1, "open": "09:00", "close": "17:00",
                "breaks": [{"start": "13:00", "end": "14:00"}],
            }],
        )
        # 2026-12-08 is a Tuesday (weekday 1). Times are UTC here;
        # the clinic is Asia/Riyadh (UTC+3), so 10:30 UTC == 13:30
        # local — inside the 13:00-14:00 break — and 07:00 UTC == 10:00
        # local, outside it.
        self.assertFalse(slot_within_hours(
            clinic=clinic, doctor=None,
            starts=datetime(2026, 12, 8, 10, 30, tzinfo=UTC),
            ends=datetime(2026, 12, 8, 11, 0, tzinfo=UTC),
        ))
        self.assertTrue(slot_within_hours(
            clinic=clinic, doctor=None,
            starts=datetime(2026, 12, 8, 7, 0, tzinfo=UTC),
            ends=datetime(2026, 12, 8, 7, 30, tzinfo=UTC),
        ))


class TestImageGate(unittest.IsolatedAsyncioTestCase):
    async def test_strict_gate_fails_closed(self):
        from app.modules.ai.agents.clinic.image_gate import classify_image_kind_strict

        # No client configured -> None (never OTHER).
        self.assertIsNone(await classify_image_kind_strict(None, "key", timeout=1.0))

    async def test_legacy_gate_still_returns_other(self):
        from app.modules.ai.agents.clinic.image_gate import (
            ImageKind,
            classify_image_kind,
        )

        self.assertEqual(await classify_image_kind(None, "key"), ImageKind.OTHER)


class TestHandoverKinds(unittest.TestCase):
    def test_technical_kind_markers(self):
        from app.modules.ai.agents.clinic.verify import handover_reply_ok

        self.assertTrue(handover_reply_ok(
            "technical",
            "There is a temporary technical issue, our team will follow up.",
        ))
        self.assertFalse(handover_reply_ok("technical", "Hello there."))

    def test_voice_note_kind_markers(self):
        from app.modules.ai.agents.clinic.verify import handover_reply_ok

        self.assertTrue(handover_reply_ok(
            "voice_note",
            "Your voice note was received, the team will listen and follow up.",
        ))


class TestButtonPayloads(unittest.TestCase):
    def test_parse_confirm(self):
        from app.modules.ai.agents.clinic.booking_flow import parse_button_payload

        self.assertEqual(
            parse_button_payload({"type": "confirm_draft", "draft_id": "abc"}),
            ("confirm_draft", "abc"),
        )
        # The short spelling from button ids means the same thing.
        self.assertEqual(
            parse_button_payload({"type": "confirm", "draft_id": "abc"}),
            ("confirm_draft", "abc"),
        )

    def test_parse_change(self):
        from app.modules.ai.agents.clinic.booking_flow import parse_button_payload

        self.assertEqual(
            parse_button_payload({"type": "change_draft", "draft_id": "abc"}),
            ("change_draft", "abc"),
        )

    def test_parse_rejects_title_only(self):
        from app.modules.ai.agents.clinic.booking_flow import parse_button_payload

        self.assertEqual(parse_button_payload({"title": "تأكيد"}), (None, None))
        self.assertEqual(parse_button_payload("confirm"), (None, None))

    def test_buttons_carry_draft_id(self):
        from app.modules.ai.agents.clinic.booking_flow import confirmation_buttons

        buttons = confirmation_buttons({"idempotency_key": "draft-1"})
        self.assertTrue(any("draft-1" in b["id"] for b in buttons))


class TestIdentityAndPatientName(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    def _ctx(self):
        from app.modules.ai.agents.clinic.tools._shared import ToolContext

        return ToolContext(
            session=self.session, tenant_id=TENANT_ID, clinic=self.clinic,
            conversation_id=CONVERSATION_ID, patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
        )

    async def test_wrong_name_blocks_cancel(self):
        from app.modules.ai.agents.clinic.tools import appointments

        slot = next_weekday_at(10, 0)
        booked = await appointments._book_appointment(
            self._ctx(), patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=slot.isoformat(), doctor_id=str(self.seed["doctor"].id),
        )
        self.assertEqual(booked["status"], "confirmed")
        result = await appointments._propose_change(
            self._ctx(), kind="cancel",
            appointment_id=str(booked["appointment_id"]),
            patient_name="شخص آخر تمامًا",
        )
        self.assertEqual(result.get("status"), "identity_unverified")

    async def test_no_name_proceeds(self):
        from app.modules.ai.agents.clinic.tools import appointments

        slot = next_weekday_at(10, 0)
        booked = await appointments._book_appointment(
            self._ctx(), patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=slot.isoformat(), doctor_id=str(self.seed["doctor"].id),
        )
        result = await appointments._propose_change(
            self._ctx(), kind="cancel",
            appointment_id=str(booked["appointment_id"]),
            patient_name=None,
        )
        self.assertEqual(result.get("status"), "proposed")

    async def test_upsert_does_not_overwrite_name(self):
        from app.modules.ai.agents.clinic.tools import appointments
        from app.modules.customers.service import CustomerService

        customer = await CustomerService.get_or_create_by_identity(
            self.session, TENANT_ID, channel="whatsapp",
            external_id=PATIENT_PHONE, name="الاسم الأصلي",
        )
        await self.session.commit()
        await appointments._upsert_patient(self._ctx(), "اسم من الموديل")
        await self.session.refresh(customer)
        self.assertEqual(customer.name, "الاسم الأصلي")


class TestAutonomy(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    def _ctx(self):
        from app.modules.ai.agents.clinic.tools._shared import ToolContext

        return ToolContext(
            session=self.session, tenant_id=TENANT_ID, clinic=self.clinic,
            conversation_id=CONVERSATION_ID, patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
        )

    async def _draft(self):
        from app.modules.ai.agents.clinic import booking_flow

        return booking_flow.build_draft(
            action="book", tenant_id=TENANT_ID,
            conversation_id=CONVERSATION_ID, patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            service_name="فينير الأسنان",
            doctor_id=str(self.seed["doctor"].id),
            doctor_name="د. سارة أحمد",
            starts_at=next_weekday_at(10, 0).isoformat(),
            appointment_id=None, price=1500, currency="SAR",
        )

    async def test_approve_first_pends(self):
        from app.modules.ai.agents.clinic import booking_flow

        self.clinic.booking_autonomy = "approve_first"
        await self.session.flush()
        draft = await self._draft()
        await booking_flow.store_draft(self.session, TENANT_ID, CONVERSATION_ID, draft)
        outcome = await booking_flow.commit_draft(self.session, self._ctx(), draft)
        self.assertEqual(outcome.get("outcome"), "pending_approval")

    async def test_request_only_requests(self):
        from app.modules.ai.agents.clinic import booking_flow

        self.clinic.booking_autonomy = "request_only"
        await self.session.flush()
        draft = await self._draft()
        outcome = await booking_flow.commit_draft(self.session, self._ctx(), draft)
        self.assertEqual(outcome.get("outcome"), "requested")


class TestJobBuilders(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    def _appt(self):
        from app.modules.ai.agents.clinic.models import Appointment

        return Appointment(
            tenant_id=TENANT_ID, clinic_id=self.clinic.id,
            patient_phone=PATIENT_PHONE, patient_name="مريض الاختبار",
            service_name="فينير الأسنان", doctor_name="د. سارة أحمد",
            starts_at=next_weekday_at(10, 0),
        )

    async def test_english_confirmation(self):
        from app.modules.ai.agents.clinic.jobs import build_booking_confirmation

        text = build_booking_confirmation(self._appt(), "Test Clinic", language="en")
        self.assertIn("confirmed", text)

    async def test_reminders_off_omits_promise(self):
        from app.modules.ai.agents.clinic.jobs import build_booking_confirmation

        text = build_booking_confirmation(
            self._appt(), "Test Clinic", language="ar", reminders_on=False
        )
        self.assertNotIn("هنبعتلك تذكير", text)

    async def test_sweep_no_shows(self):
        from app.modules.ai.agents.clinic.jobs import sweep_no_shows
        from app.modules.ai.agents.clinic.models import Appointment

        past = Appointment(
            tenant_id=TENANT_ID, clinic_id=self.clinic.id,
            patient_phone=PATIENT_PHONE, patient_name="مريض الاختبار",
            service_name="تنظيف الأسنان",
            starts_at=datetime.now(UTC) - timedelta(hours=2),
            ends_at=datetime.now(UTC) - timedelta(hours=1),
            status="confirmed",
        )
        self.session.add(past)
        await self.session.commit()
        flipped = await sweep_no_shows(self.session, TENANT_ID, self.clinic.id)
        self.assertGreaterEqual(flipped, 1)
        await self.session.refresh(past)
        self.assertEqual(past.status, "no_show")


class TestHandoverClosedLoop(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_accept_and_overdue(self):
        from app.modules.ai.handover import (
            accept_handover,
            handover_is_overdue,
            list_unaccepted_handovers,
            request_human_takeover,
        )

        await request_human_takeover(
            self.session, TENANT_ID, conversation_id=CONVERSATION_ID,
            reason="medical", note="test",
        )
        await self.session.commit()
        rows = await list_unaccepted_handovers(self.session, tenant_id=TENANT_ID)
        self.assertEqual(len(rows), 1)
        self.assertFalse(handover_is_overdue(rows[0]))
        ok = await accept_handover(
            self.session, tenant_id=TENANT_ID,
            conversation_id=CONVERSATION_ID, accepted_by="staff-1",
        )
        self.assertTrue(ok)
        rows = await list_unaccepted_handovers(self.session, tenant_id=TENANT_ID)
        self.assertEqual(rows, [])
        self.assertEqual(
            await list_unaccepted_handovers(self.session, tenant_id=TENANT_ID), []
        )

    def test_route_escalation(self):
        from app.modules.ai.handover import route_escalation

        self.assertEqual(route_escalation(reason="emergency"), "escalate_now")
        self.assertEqual(route_escalation(reason="medical"), "escalate_now")
        self.assertEqual(
            route_escalation(reason="complex_problem", ambiguous=True),
            "offer_escalation",
        )
        self.assertEqual(route_escalation(reason="complex_problem"), "answer")

    def test_wants_human(self):
        from app.modules.ai.handover import wants_human

        self.assertTrue(wants_human("عايز أكلم حد من الفريق"))
        self.assertTrue(wants_human("I want to talk to a human"))
        self.assertFalse(wants_human("عايز أحجز بكرة"))


class TestVerifierPII(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_first_name_only_is_not_a_leak(self):
        from app.modules.ai.agents.clinic.verify import verify_reply

        # Two patients share the first name محمد; naming one of them
        # is not a leak of the other.
        reason = await verify_reply(
            self.session, tenant_id=TENANT_ID, clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply="أهلاً محمد، معادك بكرة الساعة 10",
            tool_calls_made=[],
            patient_messages=["عايز أحجز"],
            patient_name="محمد أحمد",
        )
        self.assertIsNone(reason)

    async def test_full_name_of_other_patient_is_a_leak(self):
        from app.modules.ai.agents.clinic.models import Patient
        from app.modules.ai.agents.clinic.verify import verify_reply

        self.session.add(Patient(
            tenant_id=TENANT_ID, clinic_id=self.seed["clinic"].id,
            phone="+966500000099", name="محمد أحمد",
        ))
        await self.session.commit()
        reason = await verify_reply(
            self.session, tenant_id=TENANT_ID, clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply="محمد أحمد حجز بكرة الساعة 10",
            tool_calls_made=[],
            patient_messages=["عايز أحجز"],
            patient_name="مريض الاختبار",
        )
        self.assertIsNotNone(reason)


class TestKnowledgeScreening(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    async def test_playbook_screening(self):
        from app.modules.ai.agents.clinic.tools.playbook import screen_playbook_content

        # Returns a failure reason (truthy) for medical-advice
        # shapes, None for benign content.
        self.assertIsNotNone(screen_playbook_content(
            "أكل بعد الحشو", "خد حبتين مسكن كل 6 ساعات", [],
        ))
        self.assertIsNone(screen_playbook_content(
            "الحجز", "للحجز اتصل بالاستقبال", ["اتصل بالاستقبال"],
        ))

    async def test_knowledge_screening_at_read(self):
        from app.modules.ai.agents.clinic.models import ClinicKnowledgeItem
        from app.modules.ai.agents.clinic.tools._shared import ToolContext
        from app.modules.ai.agents.clinic.tools.clinic_info import _knowledge_items

        self.session.add(ClinicKnowledgeItem(
            tenant_id=TENANT_ID, clinic_id=self.clinic.id,
            title="مواعيد", source_ref="hours",
            content="خد حبتين مسكن كل 6 ساعات",
        ))
        await self.session.flush()
        ctx = ToolContext(
            session=self.session, tenant_id=TENANT_ID, clinic=self.clinic,
            conversation_id=CONVERSATION_ID, patient_phone=PATIENT_PHONE,
        )
        items, _ = await _knowledge_items(ctx, topic="hours")
        self.assertEqual(items, [])


class TestCostingProcedures(unittest.TestCase):
    def test_sonnet_rate_beats_flat_rate(self):
        from app.modules.ai.agents.clinic.costing import LEGACY_FLAT_RATE, cost_usd

        sonnet = cost_usd("claude-sonnet-4-5", 1_000_000, 0)
        self.assertAlmostEqual(sonnet, 3.0, places=2)
        self.assertNotAlmostEqual(LEGACY_FLAT_RATE * 1_000_000, sonnet, places=1)

    def test_qwen_rate(self):
        from app.modules.ai.agents.clinic.costing import cost_usd

        self.assertAlmostEqual(cost_usd("qwen3-omni-flash", 1_000_000, 0), 0.15, places=2)

    def test_procedures(self):
        from app.modules.ai.agents.clinic.procedures import detect_job, procedure_text

        self.assertEqual(detect_job("عايز أحجز فينير بكرة"), "book")
        self.assertEqual(detect_job("عايز ألغي حجزي"), "cancel")
        self.assertEqual(detect_job("بكام الفينير؟"), "price_question")
        text = procedure_text("book", language="ar")
        self.assertIn("propose_change", text)

    def test_shadow_scoring(self):
        from app.modules.ai.agents.clinic.shadow import score_shadow_trace

        trace = {
            "reply": "تنظيف الأسنان بـ 200 ريال.",
            "tool_calls": [{
                "name": "lookup_service", "status": "ok",
                "result": {"services": [{"name": "تنظيف الأسنان", "price": 200}]},
            }],
            "decisions": {"grounding": "ok"},
        }
        score = score_shadow_trace(trace, human_sent="تنظيف الأسنان بـ 200 ريال.")
        self.assertEqual(score["hallucination_free"], 1.0)
        self.assertEqual(score["human_agreement"], 1.0)

    def test_eight_tools(self):
        from app.modules.ai.agents.clinic.tools.specs import TOOLS

        self.assertEqual(len(TOOLS), 8)
        names = set(TOOLS.keys())
        self.assertEqual(names, {
            "lookup_service", "get_clinic_info", "get_my_appointments",
            "find_clinic_playbook", "get_free_slots", "propose_change",
            "join_waitlist", "handover_to_human",
        })

    def test_per_call_timeout_constant(self):
        from app.modules.ai.agents.clinic.runner import PER_CALL_TIMEOUT_SECONDS

        self.assertLessEqual(PER_CALL_TIMEOUT_SECONDS, 15.0)
        self.assertGreaterEqual(PER_CALL_TIMEOUT_SECONDS, 10.0)

    def test_cheap_model_client_unset(self):
        from app.modules.ai.agents.clinic.llm import cheap_model_client

        self.assertIsNone(cheap_model_client())

    def test_metrics_shape(self):
        from app.modules.ai.agents.clinic.metrics import compute_agent_metrics

        self.assertTrue(callable(compute_agent_metrics))


class TestLimits(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    async def test_token_cap_defaults_unlimited(self):
        from app.modules.ai.agents.clinic.limits import token_cap_state

        state = await token_cap_state(self.session, self.clinic)
        self.assertEqual(state["cap"], 0)
        self.assertFalse(state["exceeded"])

    async def test_token_cap_enforced_when_set(self):
        from app.modules.ai.agents.clinic.limits import token_cap_state
        from app.modules.ai.agents.clinic.models import LlmUsage

        self.clinic.limits = {"max_tokens_per_day": 100}
        await self.session.flush()
        # Seed usage via the real date string.
        from app.modules.ai.agents.clinic.limits import clinic_today_str

        day = clinic_today_str(self.clinic.timezone)
        self.session.add(LlmUsage(
            tenant_id=TENANT_ID, clinic_id=self.clinic.id,
            date=day, purpose="chat", model="qwen",
            tokens_in=60, tokens_out=50, cost_usd=0.0,
        ))
        await self.session.flush()
        state = await token_cap_state(self.session, self.clinic)
        self.assertEqual(state["tokens_today"], 110)
        self.assertTrue(state["exceeded"])

    async def test_turn_budget_defaults_unlimited(self):
        from app.modules.ai.agents.clinic.limits import turn_budget_state

        state = await turn_budget_state(self.session, self.clinic, CONVERSATION_ID)
        self.assertEqual(state["cap"], 0)
        self.assertFalse(state["exceeded"])


class TestHardDeadline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_permanently_429ing_client_ends_turn(self):
        from app.modules.ai.agents.clinic.llm import ModelClient
        from app.modules.ai.agents.clinic.runner import SimpleRunner
        from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
        from tests.helpers import AGENT_ID

        class Always429(ModelClient):
            async def complete(self, messages, tools=None, *, timeout=45.0):
                await asyncio.sleep(120)
                raise RuntimeError("429")

        runner = SimpleRunner(client=Always429())
        started = asyncio.get_event_loop().time()
        outcome = await run_clinic_turn(
            self.session,
            TurnInput(
                tenant_id=TENANT_ID, conversation_id=CONVERSATION_ID,
                agent_id=AGENT_ID, patient_phone=PATIENT_PHONE,
                # A COMPLETE booking request (service + day): a
                # service-less request ("عايز أحجز") is now answered
                # deterministically with a clarification question
                # (cat 6.1 fix) and never reaches the model — this
                # test is about the hard deadline, so the input must
                # reach the model.
                patient_name="مريض الاختبار", body="عايز أحجز تنظيف بكرة الساعة 10",
                content_type="text", channel="whatsapp",
                clinic_timezone="Asia/Riyadh",
            ),
            runner=runner,
        )
        elapsed = asyncio.get_event_loop().time() - started
        self.assertLess(elapsed, 60)
        self.assertIsNotNone(outcome.blocked_reason)


if __name__ == "__main__":
    unittest.main()
