"""Jobs drain queues templates with their body variables.

Regression test for the 2026-12-06 gap: the drain queued
``booking_confirmation``, ``no_show_followup`` and ``post_visit`` with
NO ``template_name``, so outside the 24h window the worker could not
send them as templates at all — and the calls that did pass a template
name used named keys (``clinic``, ``hours``, ...) which the send path
drops: ``build_send_components`` only reads ``body_params`` (a list, in
order). Every template call must therefore carry
``template_vars={"body_params": [...]}`` with the values in the exact
order the Meta template declares its {{1}}, {{2}} ... variables.
"""

import unittest
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicAgentJob,
    WaitlistEntry,
)
from app.modules.ai.agents.clinic.tools._shared import (
    as_utc_aware,
    format_datetime_label,
)
from app.modules.conversations.models import Message, MessageTemplate
from app.routers.dashboard import run_due_jobs_for_clinic
from tests.helpers import PATIENT_PHONE, make_session, seed_clinic

TEMPLATE_BODIES = {
    "booking_confirmation": "تم تأكيد حجزك في {{1}} — {{2}} مع {{3}}، {{4}}.",
    "appointment_reminder": "تذكير من {{1}}: معادك {{2}} مع {{3}} {{4}} (بعد {{5}} ساعة).",
    "no_show_followup": "من {{1}}: فاتك معاد {{2}} {{3}}.",
    "post_visit": "من {{1}}: إزيك بعد زيارتك؟",
    "review_request": "من {{1}}: شكرًا إنك زرتنا.",
    "treatment_followup": "نتمنى تكون بخير بعد {{1}}.",
    "waitlist_offer": "فاضي عندنا ميعاد {{1}} — تحب نحجزه لك؟",
}


def _label(starts_at):
    moment = as_utc_aware(starts_at)
    return format_datetime_label(moment) if moment is not None else ""


class TestJobTemplateVars(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]
        # Outside-window sends need the template mirrored approved.
        for name, body in TEMPLATE_BODIES.items():
            self.session.add(MessageTemplate(
                tenant_id=self.clinic.tenant_id, name=name,
                status="approved", language="ar",
                body_text=body, provider="whatsapp", category="UTILITY",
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

    async def _make_job(self, kind, appt=None, payload=None):
        job = ClinicAgentJob(
            tenant_id=self.clinic.tenant_id, clinic_id=self.clinic.id,
            kind=kind, appointment_id=appt.id if appt else None,
            patient_phone=PATIENT_PHONE,
            run_at=datetime.now(UTC) - timedelta(minutes=1),
            status="pending", payload=payload or {},
        )
        self.session.add(job)
        await self.session.commit()
        return job

    async def _queued(self, job_id):
        return (await self.session.execute(
            select(Message).where(Message.idempotency_key == f"job:{job_id}")
        )).scalar_one()

    async def _drain(self):
        clinic = (await self.session.execute(
            select(Clinic).where(Clinic.id == self.clinic.id)
        )).scalar_one()
        return await run_due_jobs_for_clinic(self.session, clinic)

    async def test_booking_confirmation_carries_template_and_vars(self):
        starts_at = datetime.now(UTC) + timedelta(hours=2)
        appt = await self._make_appt(starts_at=starts_at)
        job = await self._make_job("booking_confirmation", appt)
        summary = await self._drain()
        self.assertEqual(summary["done"], 1)
        msg = await self._queued(job.id)
        self.assertEqual(msg.template_name, "booking_confirmation")
        self.assertEqual(msg.template_vars["body_params"], [
            "عيادة الاختبار", "تنظيف الأسنان", "د. سارة أحمد",
            _label(starts_at),
        ])

    async def test_no_show_followup_carries_template_and_vars(self):
        starts_at = datetime.now(UTC) - timedelta(days=1)
        appt = await self._make_appt(starts_at=starts_at, status="no_show")
        job = await self._make_job("no_show_followup", appt)
        summary = await self._drain()
        self.assertEqual(summary["done"], 1)
        msg = await self._queued(job.id)
        self.assertEqual(msg.template_name, "no_show_followup")
        self.assertEqual(msg.template_vars["body_params"], [
            "عيادة الاختبار", "تنظيف الأسنان", _label(starts_at),
        ])

    async def test_post_visit_carries_template_and_vars(self):
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) - timedelta(hours=2))
        job = await self._make_job("post_visit", appt)
        summary = await self._drain()
        self.assertEqual(summary["done"], 1)
        msg = await self._queued(job.id)
        self.assertEqual(msg.template_name, "post_visit")
        self.assertEqual(msg.template_vars["body_params"], ["عيادة الاختبار"])

    async def test_reminder_carries_template_and_vars(self):
        starts_at = datetime.now(UTC) + timedelta(hours=26)
        appt = await self._make_appt(starts_at=starts_at)
        job = await self._make_job("reminder_24h", appt)
        summary = await self._drain()
        self.assertEqual(summary["done"], 1)
        msg = await self._queued(job.id)
        self.assertEqual(msg.template_name, "appointment_reminder")
        self.assertEqual(msg.template_vars["body_params"], [
            "عيادة الاختبار", "تنظيف الأسنان", "د. سارة أحمد",
            _label(starts_at), "24",
        ])

    async def test_review_and_treatment_followup_carry_template_and_vars(self):
        appt = await self._make_appt(
            starts_at=datetime.now(UTC) - timedelta(hours=2))
        review = await self._make_job("review_request", appt)
        treatment = await self._make_job("treatment_followup", appt)
        summary = await self._drain()
        self.assertEqual(summary["done"], 2)
        self.assertEqual(
            (await self._queued(review.id)).template_vars["body_params"],
            ["عيادة الاختبار"])
        self.assertEqual(
            (await self._queued(treatment.id)).template_vars["body_params"],
            ["تنظيف الأسنان"])

    async def test_waitlist_offer_carries_template_and_vars(self):
        entry = WaitlistEntry(
            tenant_id=self.clinic.tenant_id, clinic_id=self.clinic.id,
            patient_phone=PATIENT_PHONE, patient_name="مريض الاختبار",
        )
        self.session.add(entry)
        await self.session.flush()
        job = await self._make_job(
            "waitlist_offer",
            payload={"entry_id": str(entry.id),
                     "starts_at": "2026-12-07T10:00"},
        )
        summary = await self._drain()
        self.assertEqual(summary["done"], 1)
        msg = await self._queued(job.id)
        self.assertEqual(msg.template_name, "waitlist_offer")
        self.assertEqual(msg.template_vars["body_params"], ["10:00"])
