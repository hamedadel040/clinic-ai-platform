"""Unified booking validation (audit §3e): agent and manual paths agree.

The agent path (``tools/appointments._book_appointment``) and the manual
path (``routers/dashboard.create_appointment``) must reject exactly the
same slots — past, outside working hours, overlapping — and two
simultaneous manual bookings for the same doctor/slot must leave
exactly one appointment.

Most cases run against in-memory SQLite (``tests.helpers``) calling
the route functions directly. The concurrency case uses a temp-file
SQLite database with two independent sessions, because one in-memory
database cannot be shared across connections. On SQLite the advisory
lock is a no-op (the function does not exist there) — the concurrency
case proves the exactly-one outcome through the overlap check + the
partial unique index backstop; the lock itself is proven live on
Postgres (Railway branch deployment).
"""

import asyncio
import tempfile
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from fastapi import HTTPException, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.ai.agents.clinic.models import Appointment, Clinic, Doctor
from app.modules.ai.agents.clinic.tools import appointments as agent_tools
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from app.routers.dashboard import (
    AppointmentCreateRequest,
    DashboardAuth,
    RescheduleRequest,
    create_appointment,
    reschedule_appointment,
)
from app.modules.identity.models import User
from tests.helpers import (
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)


def _auth(clinic):
    user = User(id=uuid.uuid4(), email="owner-test@example.com",
                full_name="Owner Test", password_hash="x", is_active=True)
    return DashboardAuth(user=user, tenant_id=TENANT_ID, role_code="owner",
                         clinic=clinic)


def _agent_ctx(session, clinic):
    return ToolContext(
        session=session, tenant_id=TENANT_ID, clinic=clinic,
        conversation_id=CONVERSATION_ID, patient_phone=PATIENT_PHONE,
        patient_name="مريض الاختبار",
    )


class TestManualBookingValidation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]
        self.auth = _auth(self.clinic)
        self.ctx = _agent_ctx(self.session, self.clinic)

    async def asyncTearDown(self):
        await self.session.close()

    async def _manual_book(self, starts, *, phone="+966500000001", doctor=None,
                           service=None, status="confirmed", key=None):
        body = AppointmentCreateRequest(
            patient_phone=phone, patient_name="مريض الاختبار",
            doctor_id=str((doctor or self.seed["doctor"]).id),
            service_id=str((service or self.seed["cleaning"]).id),
            starts_at=starts, status=status, idempotency_key=key,
        )
        return await create_appointment(body, auth=self.auth, session=self.session,
                                        response=Response())

    async def test_manual_rejects_outside_hours(self):
        # 20:00 — the clinic closes at 17:00.
        day = next_weekday_at(20, 0)
        with self.assertRaises(HTTPException) as cm:
            await self._manual_book(day)
        self.assertEqual(cm.exception.status_code, 409)

    async def test_manual_rejects_doctor_day_off(self):
        day = next_weekday_at(10, 0)
        self.seed["doctor"].days_off = [day.date().isoformat()]
        await self.session.flush()
        with self.assertRaises(HTTPException) as cm:
            await self._manual_book(day)
        self.assertEqual(cm.exception.status_code, 409)

    async def test_manual_rejects_past_slot(self):
        past = datetime.now(UTC) - timedelta(hours=1)
        with self.assertRaises(HTTPException) as cm:
            await self._manual_book(past)
        self.assertEqual(cm.exception.status_code, 422)

    async def test_manual_rejects_overlapping_interval(self):
        # 10:00–10:30 booked; 10:15–10:45 overlaps it without sharing a start.
        first = await self._manual_book(next_weekday_at(10, 0))
        self.assertEqual(first["status"], "confirmed")
        with self.assertRaises(HTTPException) as cm:
            await self._manual_book(next_weekday_at(10, 15),
                                    phone="+966500000002")
        self.assertEqual(cm.exception.status_code, 409)
        # An identical start is rejected too.
        with self.assertRaises(HTTPException) as cm2:
            await self._manual_book(next_weekday_at(10, 0),
                                    phone="+966500000003")
        self.assertEqual(cm2.exception.status_code, 409)

    async def test_manual_happy_path_enqueues_jobs(self):
        from app.modules.ai.agents.clinic.models import ClinicAgentJob

        booked = await self._manual_book(next_weekday_at(10, 0))
        self.assertEqual(booked["status"], "confirmed")
        jobs = (await self.session.execute(
            select(ClinicAgentJob).where(
                ClinicAgentJob.appointment_id == uuid.UUID(booked["id"]))
        )).scalars().all()
        kinds = {j.kind for j in jobs}
        self.assertIn("booking_confirmation", kinds)
        self.assertIn("reminder_24h", kinds)

    async def test_manual_idempotent_retry_returns_same_row(self):
        day = next_weekday_at(10, 0)
        first = await self._manual_book(day, key="manual-key-1")
        resp = Response()
        second = await create_appointment(
            AppointmentCreateRequest(
                patient_phone="+966500000002", patient_name="مريض الاختبار",
                doctor_id=str(self.seed["doctor"].id),
                service_id=str(self.seed["cleaning"].id),
                starts_at=day, status="confirmed",
                idempotency_key="manual-key-1"),
            auth=self.auth, session=self.session, response=resp)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(second["id"], first["id"])
        count = (await self.session.execute(
            select(func.count()).select_from(Appointment).where(
                Appointment.tenant_id == TENANT_ID,
                Appointment.idempotency_key == "manual-key-1")
        )).scalar_one()
        self.assertEqual(count, 1)

    async def test_manual_acquires_advisory_lock(self):
        from app.modules.ai.agents.clinic import booking_validation as bv

        calls = []
        real_lock = bv.acquire_slot_lock

        async def _recording(session, **kwargs):
            calls.append(kwargs)
            await real_lock(session, **kwargs)

        with patch.object(bv, "acquire_slot_lock", _recording):
            await self._manual_book(next_weekday_at(10, 0))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["doctor_id"], self.seed["doctor"].id)
        self.assertEqual(calls[0]["day"], next_weekday_at(10, 0).date())

    # ------------------------------------------------ agent / manual agreement
    async def test_agent_and_manual_agree_outside_hours(self):
        day = next_weekday_at(20, 0)
        agent = await agent_tools._book_appointment(
            self.ctx, patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=day.astimezone(UTC).isoformat(),
            doctor_id=str(self.seed["doctor"].id))
        self.assertEqual((agent["status"], agent["reason"]),
                         ("slot_taken", "outside_hours"))
        with self.assertRaises(HTTPException) as cm:
            await self._manual_book(day)
        self.assertEqual(cm.exception.status_code, 409)

    async def test_agent_and_manual_agree_overlap(self):
        day = next_weekday_at(10, 0)
        agent = await agent_tools._book_appointment(
            self.ctx, patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=day.astimezone(UTC).isoformat(),
            doctor_id=str(self.seed["doctor"].id))
        self.assertEqual(agent["status"], "confirmed")
        # Manual: a 10:15 start overlaps the agent's 10:00–10:30 booking.
        with self.assertRaises(HTTPException) as cm:
            await self._manual_book(next_weekday_at(10, 15),
                                    phone="+966500000002")
        self.assertEqual(cm.exception.status_code, 409)
        # Agent: the same 10:15 start is slot_taken too.
        agent2 = await agent_tools._book_appointment(
            self.ctx, patient_name="مريض تاني",
            service_id=str(self.seed["cleaning"].id),
            starts_at=next_weekday_at(10, 15).astimezone(UTC).isoformat(),
            doctor_id=str(self.seed["doctor"].id))
        self.assertEqual((agent2["status"], agent2["reason"]),
                         ("slot_taken", "taken"))

    async def test_agent_and_manual_agree_past(self):
        past = datetime.now(UTC) - timedelta(hours=1)
        agent = await agent_tools._book_appointment(
            self.ctx, patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=past.isoformat(),
            doctor_id=str(self.seed["doctor"].id))
        self.assertEqual((agent["status"], agent["reason"]),
                         ("slot_taken", "past"))
        with self.assertRaises(HTTPException) as cm:
            await self._manual_book(past)
        self.assertEqual(cm.exception.status_code, 422)

    # ------------------------------------------------ reschedule (shared rules)
    async def test_reschedule_rejects_requested_row_holding_slot(self):
        # A REQUESTED row holding 12:00 blocks a move onto it — the agent's
        # busy intervals always included requested rows; the manual
        # reschedule used to check confirmed only.
        blocker = await self._manual_book(
            next_weekday_at(12, 0), phone="+966500000004", status="requested")
        self.assertEqual(blocker["status"], "requested")
        mine = await self._manual_book(next_weekday_at(10, 0))
        with self.assertRaises(HTTPException) as cm:
            await reschedule_appointment(
                mine["id"],
                RescheduleRequest(starts_at=next_weekday_at(12, 0)),
                auth=self.auth, session=self.session)
        self.assertEqual(cm.exception.status_code, 409)


class TestConcurrentManualBookings(unittest.IsolatedAsyncioTestCase):
    """Two simultaneous manual bookings, same doctor/slot → exactly one row."""

    async def test_two_simultaneous_bookings_leave_one_appointment(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_async_engine(
                f"sqlite+aiosqlite:///{tmp}/clinic.db",
                connect_args={"check_same_thread": False, "timeout": 30},
            )
            try:
                # Models are already registered on Base.metadata by the
                # tests.helpers import at the top of this file.
                from app.core.db import Base

                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False)
                async with maker() as seed_session:
                    seed = await seed_clinic(seed_session)
                    clinic = seed["clinic"]
                    doctor = seed["doctor"]
                    cleaning = seed["cleaning"]
                    auth = _auth(clinic)
                starts = next_weekday_at(10, 0)

                async def _book(phone):
                    async with maker() as session:
                        body = AppointmentCreateRequest(
                            patient_phone=phone, patient_name="مريض",
                            doctor_id=str(doctor.id),
                            service_id=str(cleaning.id),
                            starts_at=starts, status="confirmed",
                        )
                        return await create_appointment(
                            body, auth=auth, session=session,
                            response=Response())

                results = await asyncio.gather(
                    _book("+966500000011"), _book("+966500000012"),
                    return_exceptions=True)
                winners = [r for r in results if isinstance(r, dict)]
                losers = [r for r in results if isinstance(r, HTTPException)]
                self.assertEqual(len(winners), 1, results)
                self.assertEqual(len(losers), 1, results)
                self.assertEqual(losers[0].status_code, 409)
                async with maker() as session:
                    count = (await session.execute(
                        select(func.count()).select_from(Appointment).where(
                            Appointment.tenant_id == TENANT_ID,
                            Appointment.doctor_id == doctor.id,
                            Appointment.status == "confirmed")
                    )).scalar_one()
                self.assertEqual(count, 1)
            finally:
                await engine.dispose()


if __name__ == "__main__":
    unittest.main()
