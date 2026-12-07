"""Cancel confirmation — Hamed's decision 2026-12-07.

Before cancelling ANY appointment the agent MUST ask for confirmation
and state the appointment's date/time in that question; only an
explicit confirmation ("أيوه" / "تمام الغي" / "أكد") may commit it;
the cancellation reply itself must state the date/time.

Live bugs this closes:
- Scenario 6: the agent cancelled directly after "الغي الحجز" without
  asking. The mechanism: the confirmation question was withheld (the
  weekday gate), the draft stayed awaiting, and the patient's repeat
  "الغي الحجز" was read as the confirmation — because a bare cancel
  verb counted as one. A bare cancel request is now never a
  confirmation, and the question is asked again deterministically.
- Category 4.6: the agent asked "تبي ألغيه؟ أكد لي" WITHOUT the
  appointment's date/time. The question is now a deterministic
  read-back of the proposed appointment, like confirmation_text.

Nothing here hits the network: the model is a scripted fake client.
"""

import unittest
import uuid

from app.modules.ai.agents.clinic import booking_flow
from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)


def _input(body: str, **overrides):
    kwargs = {
        "tenant_id": TENANT_ID,
        "conversation_id": CONVERSATION_ID,
        "agent_id": AGENT_ID,
        "patient_phone": PATIENT_PHONE,
        "patient_name": "مريض الاختبار",
        "body": body,
        "content_type": "text",
        "channel": "whatsapp",
    }
    kwargs.update(overrides)
    return TurnInput(**kwargs)


def _usage():
    return {"prompt_tokens": 100, "completion_tokens": 20}


def _tool_call(name, arguments):
    return ModelResponse(
        content="",
        tool_calls=[
            ToolCall(
                id=f"call-{uuid.uuid4().hex[:8]}",
                name=name,
                arguments=arguments,
            )
        ],
        usage=_usage(),
    )


class TestCancelConfirmationClassifiers(unittest.TestCase):
    """A bare cancel request is never a confirmation."""

    def test_bare_cancel_request_does_not_confirm(self):
        # The request restated ("الغي الحجز") is not a "yes" — the
        # patient never saw (or never answered) the question.
        for text in (
            "الغي الحجز",
            "الغاء المعاد",
            "عايز ألغي",
            "الغي موعدي",
            "cancel my appointment",
        ):
            self.assertFalse(booking_flow.is_cancel_confirmation(text), text)
            self.assertFalse(booking_flow.confirms_cancel(text), text)

    def test_explicit_confirmation_still_confirms(self):
        # A confirm word with the cancel verb, or a bare imperative
        # answering "تبي ألغيه؟" directly.
        for text in ("أيوه الغيه", "تمام الغي", "أكد الإلغاء", "الغي", "الغيه"):
            self.assertTrue(booking_flow.is_cancel_confirmation(text), text)
            self.assertTrue(booking_flow.confirms_cancel(text), text)

    def test_bare_ack_and_refusal_unchanged(self):
        # "تمام" / "أيوه" alone still answer the agent's question;
        # a negated cancel still refuses it.
        for text in ("تمام", "أيوه", "نعم"):
            self.assertTrue(booking_flow.confirms_cancel(text), text)
        for text in ("مش عايز ألغي", "لا، مش عايز ألغي"):
            self.assertFalse(booking_flow.is_cancel_confirmation(text), text)
            self.assertFalse(booking_flow.confirms_cancel(text), text)

    def test_is_bare_cancel_request(self):
        for text in ("الغي الحجز", "الغاء المعاد", "عايز ألغي"):
            self.assertTrue(booking_flow.is_bare_cancel_request(text), text)
        # An explicit confirmation is not a restated request.
        self.assertFalse(booking_flow.is_bare_cancel_request("أيوه الغيه"))
        # A refusal is not a request either.
        self.assertFalse(booking_flow.is_bare_cancel_request("مش عايز ألغي"))
        # A message that also asks to book goes to the model.
        self.assertFalse(
            booking_flow.is_bare_cancel_request("الغي الحجز واحجز لي واحد جديد")
        )


class TestCancelConfirmationTexts(unittest.TestCase):
    """The question and the cancellation reply both state date/time."""

    def test_question_names_service_doctor_and_time(self):
        view = {
            "service_name": "فينير الأسنان",
            "doctor_name": "د. سارة أحمد",
            "starts_at": "2026-12-08T10:00:00+03:00",
            "label": "الثلاثاء 8 ديسمبر 2026، الساعة 10:00 ص",
        }
        text = booking_flow.cancel_confirmation_question(
            view=view, timezone="Asia/Riyadh"
        )
        self.assertIn("فينير الأسنان", text)
        self.assertIn("د. سارة أحمد", text)
        self.assertIn("10:00", text)
        self.assertIn("متأكد", text)

    def test_question_english(self):
        view = {
            "service_name": "فينير الأسنان",
            "doctor_name": "د. سارة أحمد",
            "starts_at": "2026-12-08T10:00:00+03:00",
        }
        text = booking_flow.cancel_confirmation_question(
            view=view, timezone="Asia/Riyadh", language="en"
        )
        self.assertIn("10:00 AM", text)
        self.assertIn("are you sure", text)

    def test_cancellation_reply_states_date_and_time(self):
        view = {
            "service_name": "فينير الأسنان",
            "doctor_name": "د. سارة أحمد",
            "starts_at": "2026-12-08T10:00:00+03:00",
            "label": "الثلاثاء 8 ديسمبر 2026، الساعة 10:00 ص",
        }
        text = booking_flow.confirmation_text(
            action="cancel", view=view, timezone="Asia/Riyadh"
        )
        self.assertIn("تم إلغاء معادك", text)
        self.assertIn("10:00", text)
        text_en = booking_flow.confirmation_text(
            action="cancel", view=view, timezone="Asia/Riyadh", language="en"
        )
        self.assertIn("has been cancelled", text_en)
        self.assertIn("10:00 AM", text_en)


class _TurnBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def _seed_confirmed_booking(self):
        from app.modules.ai.agents.clinic.tools import appointments
        from app.modules.ai.agents.clinic.tools._shared import ToolContext

        ctx = ToolContext(
            session=self.session,
            tenant_id=TENANT_ID,
            clinic=self.seed["clinic"],
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
        )
        booked = await appointments._book_appointment(
            ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            starts_at=next_weekday_at(10, 0).isoformat(),
            doctor_id=str(self.seed["doctor"].id),
        )
        await self.session.commit()
        return str(booked.get("appointment_id") or "")

    async def _seed_cancel_draft(self, appointment_id):
        draft = booking_flow.build_draft(
            action="cancel",
            tenant_id=TENANT_ID,
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["veneer"].id),
            service_name="فينير الأسنان",
            doctor_id=str(self.seed["doctor"].id),
            doctor_name="د. سارة أحمد",
            starts_at=next_weekday_at(10, 0).isoformat(),
            appointment_id=appointment_id,
            price=1500,
            currency="SAR",
            notes="إلغاء بطلب المريض",
        )
        await booking_flow.store_draft(
            self.session, TENANT_ID, CONVERSATION_ID, draft
        )
        await self.session.commit()
        return draft

    async def _appointments(self):
        from sqlalchemy import select

        from app.modules.ai.agents.clinic.models import Appointment

        rows = (
            await self.session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == TENANT_ID,
                    Appointment.patient_phone == PATIENT_PHONE,
                )
            )
        ).scalars().all()
        return list(rows)

    async def _seed_assistant_message(self, body):
        from app.modules.conversations.models import Message

        self.session.add(
            Message(
                tenant_id=TENANT_ID,
                conversation_id=CONVERSATION_ID,
                direction="outbound",
                sender_type="ai",
                body=body,
                content_type="text",
            )
        )
        await self.session.commit()

    async def _draft(self):
        return await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )


class NeverCalledClient:
    """The turn must not call the model at all."""

    model = "test/fake-model-1"

    def __init__(self):
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        raise AssertionError("model must not be called on this turn")


class ProposeCancelClient:
    """Proposes the cancellation, then answers with/without the time."""

    model = "test/fake-model-1"

    def __init__(self, *, with_time: bool):
        self.calls = 0
        self.with_time = with_time

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls == 1:
            return _tool_call("propose_change", {"kind": "cancel"})
        if self.with_time:
            content = "معادك فينير الأسنان الساعة 10:00 ص — تبي ألغيه؟ أكد لي."
        else:
            # The live 4.6 shape: asks, but never names the date/time.
            content = "تبي ألغيه؟ أكد لي وأنا أنفذ الإلغاء."
        return ModelResponse(content=content, usage=_usage())


class TestBareCancelRequestReasks(_TurnBase):
    async def test_repeat_cancel_request_asks_again_without_cancelling(self):
        # Scenario 6, closed: a cancel draft awaits and the patient
        # repeats "الغي الحجز" (they never saw the question). The
        # repeat is NOT a confirmation — the agent asks again, with
        # the date/time, and nothing is cancelled. No model call.
        appointment_id = await self._seed_confirmed_booking()
        await self._seed_cancel_draft(appointment_id)
        await self._seed_assistant_message(
            "تبي ألغيه؟ أكد لي وأنا أنفذ الإلغاء."
        )
        client = NeverCalledClient()
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            _input("الغي الحجز"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(client.calls, 0)
        rows = await self._appointments()
        self.assertEqual(rows[0].status, "confirmed")
        self.assertIsNotNone(await self._draft())
        self.assertIsNotNone(outcome.reply)
        self.assertIn("10:00", outcome.reply)
        self.assertIn("متأكد", outcome.reply)
        self.assertNotIn("تم إلغاء", outcome.reply)

    async def test_two_repeats_still_never_cancel(self):
        # The full scenario-6 loop: fresh request → question, repeat
        # request → question again. Still confirmed after both turns.
        await self._seed_confirmed_booking()
        runner = SimpleRunner(
            client=ProposeCancelClient(with_time=False)
        )
        outcome1 = await run_clinic_turn(
            self.session,
            _input("الغي الحجز"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertIsNotNone(outcome1.reply)
        self.assertIn("10:00", outcome1.reply)
        self.assertIn("متأكد", outcome1.reply)
        client2 = NeverCalledClient()
        runner2 = SimpleRunner(client=client2)
        outcome2 = await run_clinic_turn(
            self.session,
            _input("الغي الحجز"),
            runner=runner2,
            deadline_seconds=30.0,
        )
        self.assertEqual(client2.calls, 0)
        self.assertIsNotNone(outcome2.reply)
        self.assertIn("10:00", outcome2.reply)
        rows = await self._appointments()
        self.assertEqual(rows[0].status, "confirmed")
        self.assertIsNotNone(await self._draft())


class TestProposedCancelQuestion(_TurnBase):
    async def test_dateless_model_reply_is_replaced_with_timed_question(self):
        # The model proposes the cancellation but asks without the
        # date/time (live 4.6). The patient gets the deterministic
        # question instead; the appointment stays confirmed.
        await self._seed_confirmed_booking()
        runner = SimpleRunner(client=ProposeCancelClient(with_time=False))
        outcome = await run_clinic_turn(
            self.session,
            _input("الغي الحجز"),
            runner=runner,
            deadline_seconds=30.0,
        )
        rows = await self._appointments()
        self.assertEqual(rows[0].status, "confirmed")
        self.assertIsNotNone(await self._draft())
        self.assertIsNotNone(outcome.reply)
        self.assertIn("10:00", outcome.reply)
        self.assertIn("متأكد", outcome.reply)
        self.assertNotIn("تم إلغاء", outcome.reply)

    async def test_model_reply_that_states_the_time_is_kept(self):
        # When the model DOES name the time, its own words stand.
        await self._seed_confirmed_booking()
        runner = SimpleRunner(client=ProposeCancelClient(with_time=True))
        outcome = await run_clinic_turn(
            self.session,
            _input("الغي الحجز"),
            runner=runner,
            deadline_seconds=30.0,
        )
        rows = await self._appointments()
        self.assertEqual(rows[0].status, "confirmed")
        self.assertIsNotNone(outcome.reply)
        self.assertIn("10:00", outcome.reply)
        self.assertNotIn("متأكد إنك عايز تلغيه", outcome.reply)


class TestExplicitCancelConfirmationStillCancels(_TurnBase):
    async def test_yes_cancel_it_cancels_and_states_date_time(self):
        # "أيوه الغيه" after the question still commits the pending
        # cancellation — and the reply now states the date/time.
        appointment_id = await self._seed_confirmed_booking()
        await self._seed_cancel_draft(appointment_id)
        await self._seed_assistant_message(
            "معادك فينير الأسنان مع د. سارة أحمد الساعة 10:00 ص — "
            "تبي ألغيه؟ أكد لي وأنا أنفذ الإلغاء."
        )
        client = NeverCalledClient()
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            _input("أيوه الغيه"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(client.calls, 0)
        rows = await self._appointments()
        self.assertEqual(rows[0].status, "cancelled")
        self.assertIsNotNone(outcome.reply)
        self.assertIn("تم إلغاء معادك", outcome.reply)
        self.assertIn("10:00", outcome.reply)

    async def test_bare_ack_still_cancels(self):
        # "تمام" alone still answers the cancellation question.
        appointment_id = await self._seed_confirmed_booking()
        await self._seed_cancel_draft(appointment_id)
        await self._seed_assistant_message(
            "معادك فينير الأسنان مع د. سارة أحمد الساعة 10:00 ص — "
            "تبي ألغيه؟ أكد لي وأنا أنفذ الإلغاء."
        )
        runner = SimpleRunner(client=NeverCalledClient())
        outcome = await run_clinic_turn(
            self.session,
            _input("تمام"),
            runner=runner,
            deadline_seconds=30.0,
        )
        rows = await self._appointments()
        self.assertEqual(rows[0].status, "cancelled")
        self.assertIsNotNone(outcome.reply)
        self.assertIn("تم إلغاء معادك", outcome.reply)
        self.assertIn("10:00", outcome.reply)


if __name__ == "__main__":
    unittest.main()
