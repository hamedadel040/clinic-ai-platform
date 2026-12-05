"""Clinic tool tests — services, slots, booking, playbook, clinic info, handover."""

import unittest
from datetime import UTC, datetime

from app.modules.ai.agents.clinic.tools import appointments, clinic_info, handover, playbook, services
from app.modules.ai.agents.clinic.tools._shared import ToolContext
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


class TestServices(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    async def test_search_arabic_matching_folds_definite_article(self):
        result = await services._search_services(self.ctx, query="الفينير", limit=5)
        self.assertEqual(result["total_matches"], 1)
        self.assertEqual(result["services"][0]["name"], "فينير الأسنان")

    async def test_search_no_match_grounds_zero(self):
        result = await services._search_services(self.ctx, query="تقويم شفاف", limit=5)
        self.assertEqual(result["total_matches"], 0)
        self.assertEqual(result["services"], [])

    async def test_service_details_uses_service_duration(self):
        result = await services._get_service_details(
            self.ctx, service_id=str(self.seed["veneer"].id)
        )
        self.assertEqual(result["duration_minutes"], 60)
        from decimal import Decimal

        self.assertEqual(Decimal(result["price"]), Decimal("1500"))
        self.assertEqual(result["doctors"][0]["name"], "د. سارة أحمد")

    async def test_prices_hidden_when_show_prices_off(self):
        self.seed["clinic"].show_prices = False
        result = await services._search_services(self.ctx, query="تنظيف", limit=5)
        self.assertNotIn("price", result["services"][0])
        self.assertIn("note", result)


class TestAppointments(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    async def test_free_slots_respect_working_hours(self):
        day = next_weekday_at(10, 0)
        result = await appointments._get_free_slots(
            self.ctx, date=day.date().isoformat(), service_id=str(self.seed["cleaning"].id)
        )
        self.assertTrue(result["days"])
        slots = result["days"][0]["slots"]
        self.assertTrue(all(s["status"] == "متاح" for s in slots))
        # 30-minute service, 09:00-17:00 -> slots start at 09:00.
        self.assertTrue(any("9:00 ص" in s["label"] for s in slots))

    async def test_book_then_slot_taken_with_alternatives(self):
        day = next_weekday_at(10, 0)
        starts = day.astimezone(UTC).isoformat()
        booked = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=starts,
        )
        self.assertEqual(booked["status"], "confirmed")
        self.assertIn("label", booked)
        again = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض تاني",
            service_id=str(self.seed["cleaning"].id),
            starts_at=starts,
        )
        self.assertEqual(again["status"], "slot_taken")
        self.assertTrue(again["alternatives"])

    async def test_book_uses_service_duration(self):
        day = next_weekday_at(10, 0)
        starts = day.astimezone(UTC).isoformat()
        booked = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=starts,
        )
        self.assertEqual(booked["status"], "confirmed")
        # 60-minute service: 10:00-11:00 must be busy afterwards.
        slots = await appointments._get_free_slots(
            self.ctx, date=day.date().isoformat(), service_id=str(self.seed["veneer"].id)
        )
        labels = [s["label"] for d in slots["days"] for s in d["slots"]]
        self.assertFalse(any("10:00 ص" in label for label in labels))

    async def test_cancel_and_reschedule_by_phone(self):
        day = next_weekday_at(10, 0)
        starts = day.astimezone(UTC).isoformat()
        booked = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=starts,
        )
        mine = await appointments._get_my_appointments(self.ctx)
        self.assertEqual(mine["total_upcoming"], 1)
        new_day = next_weekday_at(11, 0)
        moved = await appointments._reschedule_appointment(
            self.ctx,
            appointment_id=booked["appointment_id"],
            new_starts_at=new_day.astimezone(UTC).isoformat(),
        )
        self.assertEqual(moved["status"], "rescheduled")
        cancelled = await appointments._cancel_appointment(
            self.ctx, appointment_id=booked["appointment_id"]
        )
        self.assertEqual(cancelled["status"], "cancelled")
        mine = await appointments._get_my_appointments(self.ctx)
        self.assertEqual(mine["total_upcoming"], 0)

    async def test_my_appointments_never_leaks_other_phones(self):
        day = next_weekday_at(10, 0)
        await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=day.astimezone(UTC).isoformat(),
        )
        other_ctx = _ctx(self.session, self.seed["clinic"], patient_phone="+966500000099")
        mine = await appointments._get_my_appointments(other_ctx)
        self.assertEqual(mine["total_upcoming"], 0)

    async def test_booking_request_is_not_confirmed(self):
        result = await appointments._submit_booking_request(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            preferred_time="بكرة الصبح",
        )
        self.assertEqual(result["status"], "requested")
        self.assertNotIn("label", result)
        self.assertIn("preferred_time", result)

    async def test_join_waitlist_returns_position(self):
        result = await appointments._join_waitlist(
            self.ctx, service_id=str(self.seed["veneer"].id)
        )
        self.assertEqual(result["status"], "waitlisted")
        self.assertEqual(result["position"], 1)


class TestPlaybookAndInfo(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    async def test_playbook_matches_arabic_problem(self):
        result = await playbook._find_clinic_playbook(
            self.ctx, problem="أقدر آكل بعد الحشو؟"
        )
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["playbooks"][0]["title"], "أكل بعد الحشو")

    async def test_playbook_generic_only_does_not_match(self):
        result = await playbook._find_clinic_playbook(self.ctx, problem="فيه مشكلة")
        self.assertEqual(result["matched"], 0)

    async def test_clinic_info_cancellation_topic(self):
        result = await clinic_info._get_clinic_info(self.ctx, topic="cancellation")
        self.assertTrue(result["items"])
        self.assertFalse(result["truncated"])
        self.assertIn("24 ساعة", result["items"][0]["content"])

    async def test_deposit_null_means_unpublished_not_zero(self):
        result = await clinic_info._get_clinic_info(self.ctx, topic="deposit")
        self.assertIsNone(result["deposit_policy"])
        self.assertEqual(result["items"], [])


class TestHandover(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    async def test_medical_handover_recorded(self):
        result = await handover._handover_to_human(
            self.ctx, reason="medical", summary="المريض بيسأل عن دواء"
        )
        self.assertEqual(result["status"], "handover_recorded")
        self.assertEqual(result["reason"], "medical")

    async def test_handover_disabled_gate(self):
        self.seed["clinic"].handoff_enabled = False
        result = await handover._handover_to_human(
            self.ctx, reason="complex_problem", summary="مشكلة"
        )
        self.assertEqual(result["status"], "handover_disabled")


if __name__ == "__main__":
    unittest.main()
