"""P0-4: late-delivery guard in the jobs drain.

A retried reminder/confirmation must never arrive after the
appointment it is about, and only for an appointment that is still
``confirmed``; ``no_show_followup`` is only for a ``no_show``
appointment. The agent-cancel half of G4 is already fixed on main
(cancel paths call ``cancel_pending_jobs``); this pins the drain-side
guard for jobs a cancel path missed and for retries whose ``run_at``
slipped past ``starts_at``.

Verification shape (REVIEW.md P0-4): book -> agent-cancel -> advance
the clock past the reminder time -> nothing sent. The cancel half is
covered by the review-2 tests; here the drain is driven directly with
a due job whose appointment is already past / in the wrong status.
"""

import unittest
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicAgentJob,
)
from app.modules.conversations.models import Message, MessageTemplate
from app.routers.dashboard import run_due_jobs_for_clinic
from tests.helpers import PATIENT_PHONE, make_session, seed_clinic


class _GuardBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]
        # The reminder send goes through the policy check as an
        # approved template outside the window — seed it approved.
        self.session.add(MessageTemplate(
            tenant_id=self.clinic.tenant_id, name="appointment_reminder",
            status="approved", language="ar",
            body_text="تذكير بموعدك في {{clinic}}.",
        ))
        await self.session.commit()

    async def asyncTearDown(self):
        await self.session.close()

    async def _make_appt(self, *, starts_at, status="confirmed"):
        appt = Appointment(
            tenant_id=self.clinic.tenant_id, clinic_id=self.clinic.id,
            patient_phone=PATIENT_PHONE, patient_name="مريض الاختبار",
            doctor_id=self.seed["doctor"].id, doctor_name="د. سارة أحمد",
            service_id=self.seed["cleaning"].id, service_name="تنظيف الأسنان",
            starts_at=starts_at, status=status,
        )
        self.session.add(appt)
        await self.session.flush()
        return appt

    async def _make_job(self, appt, kind):
        job = ClinicAgentJob(
            tenant_id=self.clinic.tenant_id, clinic_id=self.clinic.id,
            kind=kind, appointment_id=appt.id,
            patient_phone=PATIENT_PHONE,
            run_at=datetime.now(UTC) - timedelta(minutes=1),
            status="pending", payload={},
        )
        self.session.add(job)
        await self.session.commit()
        return job

    async def _load_job(self, job_id):
        return (await self.session.execute(
            select(ClinicAgentJob).where(ClinicAgentJob.id == job_id)
        )).scalar_one()

    async def _message_count(self, job_id):
        return (await self.session.execute(
            select(func.count()).select_from(Message).where(
                Message.idempotency_key == f"job:{job_id}",
            )
        )).scalar_one()

    async def _drain(self):
        clinic = (await self.session.execute(
            select(Clinic).where(Clinic.id == self.clinic.id)
        )).scalar_one()
        return await run_due_jobs_for_clinic(self.session, clinic)


class TestLateDeliveryGuard(_GuardBase):
    async def test_past_reminder_is_cancelled_not_sent(self):
        # Book -> advance the clock past the appointment -> the due
        # reminder_2h must be cancelled (appointment_passed), never
        # sent: "we're waiting for you" after the visit is a false
        # statement from the clinic.
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) - timedelta(hours=1),
        )
        job = await self._make_job(appt, "reminder_2h")
        summary = await self._drain()
        fresh = await self._load_job(job.id)
        self.assertEqual(fresh.status, "cancelled")
        self.assertEqual(fresh.last_error, "appointment_passed")
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["done"], 0)
        self.assertEqual(await self._message_count(job.id), 0)

    async def test_past_booking_confirmation_is_cancelled_not_sent(self):
        # Same guard for the confirmation: a booking_confirmation
        # queued while the worker was down must not arrive days later.
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) - timedelta(hours=1),
        )
        job = await self._make_job(appt, "booking_confirmation")
        summary = await self._drain()
        fresh = await self._load_job(job.id)
        self.assertEqual(fresh.status, "cancelled")
        self.assertEqual(fresh.last_error, "appointment_passed")
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(await self._message_count(job.id), 0)

    async def test_reminder_for_non_confirmed_appointment_is_cancelled(self):
        # A no_show appointment's reminder is stale too — reminders
        # are only for confirmed appointments.
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) + timedelta(hours=2),
            status="no_show",
        )
        job = await self._make_job(appt, "reminder_2h")
        await self._drain()
        fresh = await self._load_job(job.id)
        self.assertEqual(fresh.status, "cancelled")
        self.assertEqual(fresh.last_error, "appointment_not_confirmed")
        self.assertEqual(await self._message_count(job.id), 0)

    async def test_no_show_followup_for_confirmed_appointment_is_cancelled(self):
        # "We missed you" for an appointment that is still confirmed
        # (rebooked, or the follow-up was armed in error) is wrong.
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) - timedelta(hours=3),
            status="confirmed",
        )
        job = await self._make_job(appt, "no_show_followup")
        await self._drain()
        fresh = await self._load_job(job.id)
        self.assertEqual(fresh.status, "cancelled")
        self.assertEqual(fresh.last_error, "appointment_not_no_show")
        self.assertEqual(await self._message_count(job.id), 0)

    async def test_future_reminder_for_confirmed_appointment_still_sends(self):
        # The guard must not swallow live reminders: a confirmed
        # appointment in the future sends exactly once.
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) + timedelta(days=1),
        )
        job = await self._make_job(appt, "reminder_24h")
        summary = await self._drain()
        fresh = await self._load_job(job.id)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(fresh.status, "done")
        self.assertEqual(await self._message_count(job.id), 1)

    async def test_no_show_followup_for_no_show_appointment_passes_guard(self):
        # The guard lets a genuine no-show follow-up through: it is
        # not cancelled with appointment_not_no_show. (Whether the
        # template-less send itself completes depends on the WhatsApp
        # window policy, so this asserts the guard's decision, not
        # the send outcome.)
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) - timedelta(hours=3),
            status="no_show",
        )
        job = await self._make_job(appt, "no_show_followup")
        summary = await self._drain()
        fresh = await self._load_job(job.id)
        self.assertNotEqual(fresh.last_error, "appointment_not_no_show")
        self.assertEqual(summary["skipped"], 0)


if __name__ == "__main__":
    unittest.main()
