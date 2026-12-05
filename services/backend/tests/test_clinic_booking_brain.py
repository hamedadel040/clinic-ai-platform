"""Booking correctness tests — hours, double-booking, reminders.

Pins the agent-brain booking fixes in `tools/appointments.py`:
a model-invented time outside working hours (or on a doctor's day off)
cannot book; the partial unique index is a hard backstop against a
double booking; agent bookings get their 24h + 2h reminders; a
reschedule cancels the old time's reminders and arms fresh ones.
"""

import unittest
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.modules.ai.agents.clinic.jobs import cancel_pending_jobs, mark_no_show
from app.modules.ai.agents.clinic.models import Appointment, ClinicAgentJob, Doctor
from app.modules.ai.agents.clinic.tools import appointments
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from tests.helpers import (
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)


def _ctx(session, clinic):
    return ToolContext(
        session=session,
        tenant_id=TENANT_ID,
        clinic=clinic,
        conversation_id=CONVERSATION_ID,
        patient_phone=PATIENT_PHONE,
        patient_name="مريض الاختبار",
    )


class TestBookingGuards(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    async def _book(self, service, starts):
        return await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(service.id),
            starts_at=starts,
        )

    async def test_booking_outside_hours_returns_alternatives(self):
        # 20:00 — the clinic closes at 17:00.
        day = next_weekday_at(20, 0)
        result = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        self.assertEqual(result["status"], "slot_taken")
        self.assertEqual(result["reason"], "outside_hours")
        self.assertTrue(result["alternatives"])

    async def test_booking_on_doctor_day_off_returns_alternatives(self):
        day = next_weekday_at(10, 0)
        doctor = self.seed["doctor"]
        doctor.days_off = [day.date().isoformat()]
        await self.session.flush()
        result = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        self.assertEqual(result["status"], "slot_taken")
        self.assertEqual(result["reason"], "outside_hours")

    async def test_booking_before_open_returns_alternatives(self):
        day = next_weekday_at(7, 0)
        result = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        self.assertEqual(result["status"], "slot_taken")
        self.assertEqual(result["reason"], "outside_hours")

    async def test_unique_index_blocks_double_booking_at_db_level(self):
        day = next_weekday_at(10, 0)
        starts = day.astimezone(UTC)
        booked = await self._book(self.seed["cleaning"], starts.isoformat())
        self.assertEqual(booked["status"], "confirmed")
        # Bypass the tool's own check: insert the same slot directly.
        twin = Appointment(
            tenant_id=TENANT_ID,
            clinic_id=self.seed["clinic"].id,
            patient_phone="+966500000099",
            patient_name="مريض تاني",
            doctor_id=self.seed["doctor"].id,
            doctor_name=self.seed["doctor"].name,
            service_id=self.seed["cleaning"].id,
            service_name="تنظيف الأسنان",
            starts_at=starts,
            ends_at=starts + timedelta(minutes=30),
            status="confirmed",
            source="agent",
        )
        self.session.add(twin)
        with self.assertRaises(IntegrityError):
            await self.session.flush()
        await self.session.rollback()

    async def test_agent_booking_schedules_reminders(self):
        day = next_weekday_at(10, 0)
        booked = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        self.assertEqual(booked["status"], "confirmed")
        appt = (
            await self.session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == TENANT_ID,
                    Appointment.patient_phone == PATIENT_PHONE,
                    Appointment.status == "confirmed",
                )
            )
        ).scalar_one()
        jobs = (
            await self.session.execute(
                select(ClinicAgentJob).where(ClinicAgentJob.appointment_id == appt.id)
            )
        ).scalars().all()
        kinds = sorted(j.kind for j in jobs)
        self.assertIn("booking_confirmation", kinds)
        self.assertIn("reminder_24h", kinds)
        self.assertIn("reminder_2h", kinds)

    async def test_reschedule_rearms_reminders(self):
        day = next_weekday_at(10, 0)
        booked = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        self.assertEqual(booked["status"], "confirmed")
        appt_id = booked["appointment_id"]
        new_day = next_weekday_at(11, 0)
        moved = await appointments._reschedule_appointment(
            self.ctx,
            appointment_id=appt_id,
            new_starts_at=new_day.astimezone(UTC).isoformat(),
        )
        self.assertEqual(moved["status"], "rescheduled")
        from uuid import UUID as _UUID

        jobs = (
            await self.session.execute(
                select(ClinicAgentJob).where(
                    ClinicAgentJob.appointment_id == _UUID(str(appt_id))
                )
            )
        ).scalars().all()
        by_kind = {}
        for job in jobs:
            by_kind.setdefault(job.kind, []).append(job.status)
        # The old 24h reminder was cancelled; a fresh one is pending.
        self.assertIn("cancelled", by_kind.get("reminder_24h", []))
        self.assertIn("pending", by_kind.get("reminder_24h", []))
        self.assertIn("pending", by_kind.get("booking_confirmation", []))

    async def test_cancel_pending_jobs_helper(self):
        day = next_weekday_at(10, 0)
        booked = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        from uuid import UUID as _UUID

        appt_uuid = _UUID(str(booked["appointment_id"]))
        cancelled = await cancel_pending_jobs(
            self.session, appt_uuid, kinds=("reminder_24h",)
        )
        self.assertEqual(cancelled, 1)
        remaining = (
            await self.session.execute(
                select(ClinicAgentJob).where(
                    ClinicAgentJob.appointment_id == appt_uuid,
                    ClinicAgentJob.status == "pending",
                )
            )
        ).scalars().all()
        self.assertTrue(all(j.kind != "reminder_24h" for j in remaining))

    async def test_agent_cancel_cancels_all_pending_job_kinds(self):
        # P1-3: the agent's cancel used to leave every job behind, so a
        # cancelled patient still got the confirmation, reminders and
        # follow-ups. ALL pending kinds must die with the appointment.
        day = next_weekday_at(10, 0)
        booked = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        self.assertEqual(booked["status"], "confirmed")
        from uuid import UUID as _UUID

        appt_uuid = _UUID(str(booked["appointment_id"]))
        for kind in ("post_visit", "review_request", "treatment_followup", "no_show_followup"):
            self.session.add(
                ClinicAgentJob(
                    tenant_id=TENANT_ID,
                    clinic_id=self.seed["clinic"].id,
                    kind=kind,
                    appointment_id=appt_uuid,
                    patient_phone=PATIENT_PHONE,
                    run_at=datetime.now(UTC) + timedelta(days=1),
                    status="pending",
                    payload={},
                )
            )
        await self.session.flush()
        cancelled = await appointments._cancel_appointment(
            self.ctx, appointment_id=booked["appointment_id"]
        )
        self.assertEqual(cancelled["status"], "cancelled")
        jobs = (
            await self.session.execute(
                select(ClinicAgentJob).where(ClinicAgentJob.appointment_id == appt_uuid)
            )
        ).scalars().all()
        self.assertTrue(jobs)
        self.assertTrue(
            all(j.status == "cancelled" for j in jobs),
            [(j.kind, j.status) for j in jobs],
        )

    async def test_mark_no_show_cancels_stale_reminders(self):
        # P1-3: a no-show used to keep its confirmation and 24h/2h
        # reminders pending, so the patient was reminded about a visit
        # they already missed. Only the fresh no-show follow-up survives.
        day = next_weekday_at(10, 0)
        booked = await self._book(self.seed["cleaning"], day.astimezone(UTC).isoformat())
        self.assertEqual(booked["status"], "confirmed")
        from uuid import UUID as _UUID

        appt_uuid = _UUID(str(booked["appointment_id"]))
        appt = await mark_no_show(
            self.session, TENANT_ID, self.seed["clinic"].id, appt_uuid
        )
        self.assertEqual(appt.status, "no_show")
        jobs = (
            await self.session.execute(
                select(ClinicAgentJob).where(ClinicAgentJob.appointment_id == appt_uuid)
            )
        ).scalars().all()
        by_kind = {j.kind: j.status for j in jobs}
        self.assertEqual(by_kind.get("booking_confirmation"), "cancelled")
        self.assertEqual(by_kind.get("reminder_24h"), "cancelled")
        self.assertEqual(by_kind.get("reminder_2h"), "cancelled")
        followups = [j for j in jobs if j.kind == "no_show_followup"]
        self.assertEqual(len(followups), 1)
        self.assertEqual(followups[0].status, "pending")
class TestFreeSlotsCoverTheWholeDay(unittest.IsolatedAsyncioTestCase):
    """get_free_slots must not truncate the day (live bug, run 3).

    With the old cap of 8, a 60-minute service on a 09:00-21:00 day only
    ever showed 09:00-16:00 — the model then told a live patient that
    17:00 was "taken" and 19:00 "doesn't exist", while the appointments
    table was empty. The cap is now 24 (a full day at 30-minute steps).
    """

    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    async def test_evening_slots_are_listed(self):
        from datetime import date as _date

        clinic = self.seed["clinic"]
        clinic.working_hours = [
            {"weekday": d, "open": "09:00", "close": "21:00"} for d in range(7)
        ]
        await self.session.flush()
        day = _date.today() + timedelta(days=3)
        result = await appointments._get_free_slots(
            self.ctx,
            date=day.isoformat(),
            service_id=str(self.seed["veneer"].id),
        )
        self.assertEqual(len(result["days"]), 1)
        slots = result["days"][0]["slots"]
        labels = [s["label"] for s in slots]
        # 60-minute steps over 09:00-21:00: 12 slots, 09:00 through 20:00.
        self.assertEqual(len(slots), 12)
        self.assertTrue(any("5:00 م" in label for label in labels))
        self.assertTrue(any("7:00 م" in label for label in labels))
        self.assertTrue(any("8:00 م" in label for label in labels))

    async def test_slot_starts_at_is_clinic_local(self):
        # Live bug (run 4): slots carried a UTC ISO ("14:00") next to a
        # local label ("5:00 م") and the model quoted the UTC hour. The
        # ISO the model sees must be clinic-local too.
        from datetime import date as _date

        clinic = self.seed["clinic"]
        clinic.working_hours = [
            {"weekday": d, "open": "09:00", "close": "21:00"} for d in range(7)
        ]
        await self.session.flush()
        day = _date.today() + timedelta(days=3)
        result = await appointments._get_free_slots(
            self.ctx,
            date=day.isoformat(),
            service_id=str(self.seed["veneer"].id),
        )
        slots = result["days"][0]["slots"]
        five_pm = [s for s in slots if "5:00 م" in s["label"]]
        self.assertEqual(len(five_pm), 1)
        self.assertIn("17:00", five_pm[0]["starts_at"])
        self.assertIn("+03:00", five_pm[0]["starts_at"])


class TestAppointmentViewLocalTime(unittest.IsolatedAsyncioTestCase):
    """Booked-appointment views must render in clinic-local time.

    Live bug (run 4): the view carried UTC "14:00" and a label built
    from the UTC moment, so the model told the patient their 17:00
    appointment was at "2 PM" — twice (reschedule + cancel turns).
    """

    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    async def test_booked_view_label_and_iso_are_local(self):
        day = next_weekday_at(16, 0)  # 16:00 Riyadh
        result = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=day.astimezone(UTC).isoformat(),
        )
        self.assertEqual(result["status"], "confirmed")
        self.assertIn("4:00 م", result["label"])
        self.assertIn("16:00", result["starts_at"])
        self.assertIn("+03:00", result["starts_at"])

    async def test_focus_line_says_booked_and_confirmed(self):
        from app.modules.ai.agents.clinic.turn import _appointment_focus_line

        day = next_weekday_at(16, 0)
        result = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=day.astimezone(UTC).isoformat(),
        )
        line = await _appointment_focus_line(
            self.session, TENANT_ID, uuid.UUID(result["appointment_id"]), "Asia/Riyadh"
        )
        self.assertIsNotNone(line)
        self.assertTrue(line.startswith("المعاد المحجوز والمؤكد:"))
        self.assertIn("تنظيف الأسنان", line)


if __name__ == "__main__":
    unittest.main()
