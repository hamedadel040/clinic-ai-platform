"""A cancelled appointment must not block re-booking the same slot.

Live bug 2026-12-07 (trace 7ac98fa1): the Category 4 re-run proposed
cleaning Tue 8 Dec 9:00 AM, the patient said "تمام، احجز", and the
commit failed with "slot_taken" — the patient was told "الوقت ده
اتحجز للأسف" even though the slot was free (the reply even listed
9:00 AM among the free alternatives).

Root cause: the draft idempotency key is DETERMINISTIC (same proposal
→ same key), and the earlier Category 4 test booking for the same
slot (appointment 4a6253c1) was cancelled but still carried that key.
The ``uq_appointments_idempotency_key`` unique index was partial only
on ``idempotency_key IS NOT NULL``, so the cancelled row still
collided with the new insert; the IntegrityError handler reported the
collision as ``slot_taken``. The slot-availability check itself was
fine (it already excludes cancelled rows) — the collision was at the
index.

Fix: the index is partial on ``status IN ('confirmed','requested')``
too (migration 017), so a cancelled row no longer blocks a re-booking
with the same key. The idempotency guarantee is unchanged: a retried
commit still converges on the confirmed row (reconcile lookup in
``commit_draft``), and the index still blocks two live bookings with
one key.

Nothing here hits the network: the model is never called.
"""

import unittest
import uuid

from sqlalchemy import select

from app.modules.ai.agents.clinic import booking_flow
from app.modules.ai.agents.clinic.models import Appointment
from app.modules.ai.agents.clinic.tools import appointments
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from tests.helpers import (
    AGENT_ID,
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


class TestCancelledSlotRebook(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.ctx = _ctx(self.session, self.seed["clinic"])

    async def asyncTearDown(self):
        await self.session.close()

    def _slot(self, hour=9):
        return next_weekday_at(hour, 0).isoformat()

    def _draft_key(self, starts_at, conversation_id=CONVERSATION_ID, phone=PATIENT_PHONE):
        return booking_flow.draft_idempotency_key(
            tenant_id=TENANT_ID,
            conversation_id=conversation_id,
            action="book",
            service_id=str(self.seed["cleaning"].id),
            doctor_id=str(self.seed["doctor"].id),
            starts_at=starts_at,
            appointment_id=None,
            patient_phone=phone,
        )

    async def _confirmed_rows(self):
        return (
            await self.session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == TENANT_ID,
                    Appointment.status == "confirmed",
                )
            )
        ).scalars().all()

    async def test_live_7ac98fa1_commit_after_cancel_succeeds(self):
        """The live bug: propose 9:00, book it, cancel it, propose the
        same 9:00 again (same deterministic key), confirm — the commit
        must succeed, not report slot_taken."""
        slot = self._slot(9)
        key = self._draft_key(slot)

        booked = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=slot,
            doctor_id=str(self.seed["doctor"].id),
            idempotency_key=key,
        )
        self.assertEqual(booked["status"], "confirmed")
        await self.session.commit()

        cancelled = await appointments._cancel_appointment(
            self.ctx, appointment_id=booked["appointment_id"]
        )
        self.assertEqual(cancelled["status"], "cancelled")
        await self.session.commit()

        proposed = await appointments._propose_booking(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=slot,
            doctor_id=str(self.seed["doctor"].id),
        )
        self.assertEqual(proposed["status"], "proposed")
        draft = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        self.assertIsNotNone(draft)
        # The re-proposal reuses the cancelled booking's key (the key
        # is deterministic on the proposal) — that is the collision.
        self.assertEqual(draft["idempotency_key"], key)

        outcome = await booking_flow.commit_draft(self.session, self.ctx, draft)
        self.assertEqual(outcome["outcome"], "committed", outcome)
        self.assertEqual(outcome["view"]["status"], "confirmed")
        rows = await self._confirmed_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].idempotency_key, key)

    async def test_book_reuses_key_after_cancel(self):
        """The index itself: a second insert with a cancelled row's
        key must succeed (the cancelled row does not occupy the key)."""
        slot = self._slot(9)
        key = self._draft_key(slot)

        first = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=slot,
            doctor_id=str(self.seed["doctor"].id),
            idempotency_key=key,
        )
        self.assertEqual(first["status"], "confirmed")
        await self.session.commit()
        await appointments._cancel_appointment(
            self.ctx, appointment_id=first["appointment_id"]
        )
        await self.session.commit()

        second = await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=slot,
            doctor_id=str(self.seed["doctor"].id),
            idempotency_key=key,
        )
        self.assertEqual(second["status"], "confirmed", second)
        self.assertNotEqual(
            second["appointment_id"], first["appointment_id"]
        )

    async def test_genuinely_taken_slot_still_slot_taken_on_commit(self):
        """Guard: the fix must not disable the real slot check. A
        second draft for the same slot (different key — another
        patient) still fails the commit with slot_taken when the first
        booking is live."""
        slot = self._slot(9)
        key_a = self._draft_key(slot)
        await appointments._book_appointment(
            self.ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=slot,
            doctor_id=str(self.seed["doctor"].id),
            idempotency_key=key_a,
        )
        await self.session.commit()

        other_conversation = uuid.UUID("44444444-4444-4444-4444-444444444444")
        draft_b = booking_flow.build_draft(
            action="book",
            tenant_id=TENANT_ID,
            conversation_id=other_conversation,
            patient_phone="+966500000002",
            patient_name="مريض آخر",
            service_id=str(self.seed["cleaning"].id),
            service_name="تنظيف الأسنان",
            doctor_id=str(self.seed["doctor"].id),
            doctor_name="د. سارة أحمد",
            starts_at=slot,
            appointment_id=None,
            price=200.0,
            currency="SAR",
        )
        self.assertNotEqual(draft_b["idempotency_key"], key_a)
        ctx_b = _ctx(
            self.session,
            self.seed["clinic"],
            conversation_id=other_conversation,
            patient_phone="+966500000002",
            patient_name="مريض آخر",
        )
        outcome = await booking_flow.commit_draft(self.session, ctx_b, draft_b)
        self.assertEqual(outcome["outcome"], "slot_taken", outcome)
        self.assertEqual(len(await self._confirmed_rows()), 1)
