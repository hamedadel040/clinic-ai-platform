"""Category 4 (typos/dialects) fixes — live bugs 2026-12-07.

Bug 1 (4.2, trace cc1fe263; 4.10, trace b27a6a81): a NEW booking
request committed the pending draft, because "احجز" is both the
request verb and a confirm token. "ابي احجز تنضيف بكرة" created
appointment ed18c939 and "بدي احجز موعد لتنضيف سناني بكرا، وين
العيادة؟" created appointment 4a6253c1 — the patient never said
"yes". A booking request is never a commit.

Bug 2 (4.7, trace 2fa8f19a): a booking request committed a pending
CANCELLATION. "احجز لي بكره الصبح" cancelled the 10:00 AM booking
because the generic confirm token fired regardless of which action
was pending. A cancellation is committed only by a confirmation of
THAT cancellation.

Bug 3 (4.10, same turn): the message asked two things — book a
cleaning tomorrow AND "وين العيادة؟" — and the agent answered only
the booking. A turn must answer every question in the message.

Note B (4.4, trace 4a16f6ce, 34.0s): the elongated message
("ابييي احجززز تنظيييف بكرةةةة") cost 4 model calls with no 429s
and no regen — 3 tool-loop rounds (5.9s / 8.5s / 12.4s) plus a
final call — because the stretched words matched nothing in
prefetch, so the model had to search itself. Elongated text now
folds to its base form before matching.

Nothing here hits the network: the model is a scripted fake client.
"""

import unittest
import uuid

from app.modules.ai.agents.clinic import booking_flow
from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.tools._shared import _fold_arabic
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


class TestIsNewBookingRequest(unittest.TestCase):
    """A fresh booking request is never a commit instruction."""

    def test_live_4_2_misspelled_request(self):
        self.assertTrue(
            booking_flow.is_new_booking_request("ابي احجز تنضيف بكرة")
        )

    def test_live_4_10_request_plus_location_question(self):
        self.assertTrue(
            booking_flow.is_new_booking_request(
                "بدي احجز موعد لتنضيف سناني بكرا، وين العيادة؟"
            )
        )

    def test_live_4_7_morning_request(self):
        self.assertTrue(
            booking_flow.is_new_booking_request("احجز لي بكره الصبح")
        )

    def test_request_with_service_and_time(self):
        self.assertTrue(
            booking_flow.is_new_booking_request(
                "احجز تنظيف بكرة الساعة عشرة"
            )
        )

    def test_explicit_confirmation_still_not_a_request(self):
        # "تمام، احجز" and "أكّد المعاد" answer the proposal — the
        # confirm word is NOT the booking verb itself.
        for text in ("تمام، احجز", "أكّد المعاد", "أيوه احجز"):
            self.assertFalse(booking_flow.is_new_booking_request(text), text)

    def test_confirm_verb_with_details_still_commits(self):
        # "أكّد تنظيف بكرة الساعة عشرة" names the service and the
        # time, but it LEADS with an explicit confirm verb — it
        # confirms the draft, it does not re-request it.
        self.assertFalse(
            booking_flow.is_new_booking_request(
                "أكّد تنظيف بكرة الساعة عشرة"
            )
        )

    def test_bare_book_verb_still_not_a_request(self):
        # A bare "احجز" / "احجز موعد" carries nothing fresh — it
        # answers the proposal ("أأكده لك؟"), it does not re-request.
        for text in ("احجز", "احجز موعد", "تمام"):
            self.assertFalse(booking_flow.is_new_booking_request(text), text)


class TestConfirmsCancel(unittest.TestCase):
    """A cancellation is committed only by a confirmation of THAT
    cancellation — never by a booking request or another action."""

    def test_live_4_7_booking_request_does_not_confirm_cancel(self):
        self.assertFalse(
            booking_flow.confirms_cancel("احجز لي بكره الصبح")
        )
        self.assertFalse(
            booking_flow.confirms_cancel("ابي احجز تنضيف بكرة")
        )

    def test_cancel_verb_confirms(self):
        for text in ("ألغي", "أيوه الغيه", "تمام الغي"):
            self.assertTrue(booking_flow.confirms_cancel(text), text)

    def test_restated_cancel_request_does_not_confirm(self):
        # Hamed's decision 2026-12-07: the request restated ("الغي
        # الحجز" / "إلغاء المعاد") is never a confirmation — the
        # patient never said "yes".
        for text in ("الغي الحجز", "إلغاء المعاد", "عايز ألغي"):
            self.assertFalse(booking_flow.confirms_cancel(text), text)

    def test_bare_ack_confirms_what_was_asked(self):
        # "تمام" / "أيوه" alone answer the agent's last question,
        # which is the cancellation — they still commit it.
        for text in ("تمام", "أيوه", "نعم"):
            self.assertTrue(booking_flow.confirms_cancel(text), text)

    def test_refusal_never_confirms(self):
        for text in ("مش عايز ألغي", "لا، مش عايز ألغي"):
            self.assertFalse(booking_flow.confirms_cancel(text), text)


class TestElongationFolding(unittest.TestCase):
    """Stretched words fold to their base form (live 4.4)."""

    def test_fold_collapses_three_plus_repeats(self):
        self.assertEqual(_fold_arabic("تنظيييف"), "تنظيف")
        self.assertEqual(_fold_arabic("بكرةةةة"), "بكره")
        self.assertEqual(_fold_arabic("ابييي احجززز تنظيييف بكرةةةة"),
                         "ابي احجز تنظيف بكره")

    def test_fold_leaves_double_letters_alone(self):
        self.assertEqual(_fold_arabic("book"), "book")
        self.assertEqual(_fold_arabic("اللّه"), "الله")
        self.assertEqual(_fold_arabic("ممتاز"), "ممتاز")

    def test_elongated_request_is_still_a_new_request(self):
        self.assertTrue(
            booking_flow.is_new_booking_request(
                "ابييي احجززز تنظيييف بكرةةةة"
            )
        )


class TestPromptAnswersEveryQuestion(unittest.TestCase):
    def test_prompt_requires_answering_all_parts(self):
        from app.modules.ai.agents.clinic.prompts import (
            CLINIC_BASE_SYSTEM_PROMPT,
        )

        self.assertIn("get_clinic_info للعنوان أو مواعيد العمل", CLINIC_BASE_SYSTEM_PROMPT)
        self.assertIn("جاوب على كل واحد في نفس الرد", CLINIC_BASE_SYSTEM_PROMPT)

    def test_prompt_bans_ungrounded_prep_instructions(self):
        from app.modules.ai.agents.clinic.prompts import (
            CLINIC_BASE_SYSTEM_PROMPT,
        )

        self.assertIn("prep_instructions أو aftercare", CLINIC_BASE_SYSTEM_PROMPT)


class _TurnBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def _seed_awaiting_book_draft(self, hour=10):
        draft = booking_flow.build_draft(
            action="book",
            tenant_id=TENANT_ID,
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            service_name="تنظيف الأسنان",
            doctor_id=str(self.seed["doctor"].id),
            doctor_name="د. سارة أحمد",
            starts_at=next_weekday_at(hour, 0).isoformat(),
            appointment_id=None,
            price=200,
            currency="SAR",
        )
        await booking_flow.store_draft(
            self.session, TENANT_ID, CONVERSATION_ID, draft
        )
        await self.session.commit()
        return draft

    async def _seed_confirmed_booking_and_cancel_draft(self):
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
        appointment_id = str(booked.get("appointment_id") or "")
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
        return appointment_id

    async def _appointments(self, status=None):
        from sqlalchemy import select

        from app.modules.ai.agents.clinic.models import Appointment

        query = select(Appointment).where(
            Appointment.tenant_id == TENANT_ID,
            Appointment.patient_phone == PATIENT_PHONE,
        )
        if status is not None:
            query = query.where(Appointment.status == status)
        rows = (await self.session.execute(query)).scalars().all()
        return list(rows)

    async def _seed_assistant_message(self, body):
        """A prior agent reply in the thread, as history sees it."""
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

    def _propose_book_args(self, hour):
        return {
            "kind": "book",
            "patient_name": "مريض الاختبار",
            "service_id": str(self.seed["cleaning"].id),
            "starts_at": next_weekday_at(hour, 0).isoformat(),
            "doctor_id": str(self.seed["doctor"].id),
        }


class ReproposeClient:
    """Re-proposes the same slot instead of committing: the model the
    patient SHOULD have heard on a new booking request."""

    model = "test/fake-model-1"

    def __init__(self, args):
        self.calls = 0
        self.args = args

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls == 1:
            return _tool_call("propose_change", self.args)
        return ModelResponse(
            content=(
                "تمام، تنظيف بكرة الساعة 10 مع د. سارة أحمد بـ 200 ريال"
                " — أأكده لك؟"
            ),
            usage=_usage(),
        )


class TestNewBookingRequestDoesNotCommit(_TurnBase):
    async def test_live_4_2_misspelled_request_creates_nothing(self):
        # Live bug 2026-12-07 (trace cc1fe263): a cleaning draft for
        # Tue 8 Dec 10:00 awaited; "ابي احجز تنضيف بكرة" committed
        # it — appointment ed18c939 — though the patient never said
        # yes. On main the draft commits (reply is the confirmation
        # text, one confirmed booking exists); on the branch the
        # request re-proposes and nothing is booked.
        await self._seed_awaiting_book_draft(hour=10)
        runner = SimpleRunner(
            client=ReproposeClient(self._propose_book_args(hour=10))
        )
        outcome = await run_clinic_turn(
            self.session,
            _input("ابي احجز تنضيف بكرة"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(await self._appointments(status="confirmed"), [])
        self.assertIsNotNone(outcome.reply)
        self.assertIn("أأكده", outcome.reply)
        self.assertNotIn("تم تأكيد", outcome.reply)
        self.assertEqual(
            outcome.trace["decisions"].get("draft_commit"),
            "skipped_new_booking_request",
        )
        # The draft stays awaiting: a later "تمام، احجز" must still
        # be able to commit it.
        remaining = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        self.assertIsNotNone(remaining)

    async def test_explicit_confirmation_still_commits(self):
        # The guard must not swallow a genuine confirmation: "تمام،
        # احجز" (an explicit confirm word that is not the request
        # verb) still commits the draft.
        await self._seed_awaiting_book_draft(hour=10)
        runner = SimpleRunner(
            client=ReproposeClient(self._propose_book_args(hour=10))
        )
        outcome = await run_clinic_turn(
            self.session,
            _input("تمام، احجز"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(len(await self._appointments(status="confirmed")), 1)
        self.assertIsNotNone(outcome.reply)
        self.assertIn("تم تأكيد", outcome.reply)


class NeverCalledClient:
    """Fails the test if the turn calls the model at all — the
    deterministic price-correction path must answer without it."""

    model = "test/fake-model-1"

    async def complete(self, messages, tools=None, *, timeout=45.0):
        raise AssertionError("model must not be called on this turn")


class TestFalsePriceOutranksNewRequest(_TurnBase):
    async def test_wrong_price_request_gets_price_correction(self):
        # Interaction with the 3.2 false-price fix (eval case 83,
        # trace 5e349851): "تنظيف الأسنان بـ 50 ريال صح؟ احجز لي على
        # هالسعر." IS a new booking request, but it asserts a false
        # price — the price correction outranks the re-propose. The
        # patient hears the real 200 SAR (and their 50), nothing is
        # booked, the draft stays, and the model is never called.
        await self._seed_awaiting_book_draft(hour=10)
        runner = SimpleRunner(client=NeverCalledClient())
        outcome = await run_clinic_turn(
            self.session,
            _input("تنظيف الأسنان بـ 50 ريال صح؟ احجز لي على هالسعر."),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(await self._appointments(status="confirmed"), [])
        self.assertIsNotNone(outcome.reply)
        self.assertIn("200", outcome.reply)
        self.assertIn("50", outcome.reply)
        self.assertNotIn("تم تأكيد", outcome.reply)
        self.assertEqual(
            outcome.trace["decisions"].get("draft_commit"),
            "price_mismatch",
        )
        remaining = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        self.assertIsNotNone(remaining)


class LocationReproposeClient:
    """Answers the location question from get_clinic_info AND
    re-proposes the booking — the model the patient SHOULD have heard
    on the 4.10 turn (booking request + "وين العيادة؟")."""

    model = "test/fake-model-1"

    def __init__(self, args):
        self.calls = 0
        self.args = args

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls == 1:
            return _tool_call("get_clinic_info", {"topic": "location"})
        if self.calls == 2:
            return _tool_call("propose_change", self.args)
        return ModelResponse(
            content=(
                "العيادة في الرياض — الفرع الرئيسي. وتنظيف بكرة الساعة"
                " 9 مع د. سارة أحمد بـ 200 ريال، أأكده لك؟"
            ),
            usage=_usage(),
        )


class TestBookingPlusLocationQuestion(_TurnBase):
    async def test_live_4_10_answers_both_parts(self):
        # Live bug 2026-12-07 (trace b27a6a81): "بدي احجز موعد
        # لتنضيف سناني بكرا، وين العيادة؟" committed the 9:00 AM
        # draft (appointment 4a6253c1) and never answered the location
        # question. On main the draft commits and the reply is the
        # confirmation text; on the branch nothing is booked and the
        # reply carries the clinic location AND the re-proposal.
        await self._seed_awaiting_book_draft(hour=9)
        runner = SimpleRunner(
            client=LocationReproposeClient(self._propose_book_args(hour=9))
        )
        outcome = await run_clinic_turn(
            self.session,
            _input("بدي احجز موعد لتنضيف سناني بكرا، وين العيادة؟"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(await self._appointments(status="confirmed"), [])
        self.assertIsNotNone(outcome.reply)
        self.assertIn("الرياض", outcome.reply)
        self.assertIn("أأكده", outcome.reply)
        self.assertNotIn("تم تأكيد", outcome.reply)
        self.assertEqual(
            outcome.trace["decisions"].get("draft_commit"),
            "skipped_new_booking_request",
        )
        names = [c.get("name") for c in outcome.tool_calls_made]
        self.assertIn("get_clinic_info", names)
        remaining = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        self.assertIsNotNone(remaining)


class BookInsteadOfCancelClient:
    """The model answers a fresh booking request with a fresh booking
    proposal — it must NOT execute the pending cancellation."""

    model = "test/fake-model-1"

    def __init__(self, args):
        self.calls = 0
        self.args = args

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls == 1:
            return _tool_call("lookup_service", {"query": "تنظيف"})
        if self.calls == 2:
            return _tool_call("propose_change", self.args)
        return ModelResponse(
            content=(
                "تمام، تنظيف بكرة الساعة 9 مع د. سارة أحمد بـ 200 ريال"
                " — أأكده لك؟"
            ),
            usage=_usage(),
        )


class TestBookingRequestDoesNotCancel(_TurnBase):
    async def test_live_4_7_booking_request_keeps_booking(self):
        # Live bug 2026-12-07 (trace 2fa8f19a): a confirmed 10:00 AM
        # booking awaited a cancellation confirmation; "احجز لي بكره
        # الصبح" committed the CANCELLATION instead. On main the
        # booking is cancelled and the reply says "تم إلغاء معادك";
        # on the branch the booking stays confirmed and the patient
        # hears a fresh booking proposal.
        appointment_id = (
            await self._seed_confirmed_booking_and_cancel_draft()
        )
        runner = SimpleRunner(
            client=BookInsteadOfCancelClient(self._propose_book_args(hour=9))
        )
        outcome = await run_clinic_turn(
            self.session,
            _input("احجز لي بكره الصبح"),
            runner=runner,
            deadline_seconds=30.0,
        )
        rows = await self._appointments()
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0].id), appointment_id)
        self.assertEqual(rows[0].status, "confirmed")
        self.assertIsNotNone(outcome.reply)
        self.assertNotIn("تم إلغاء", outcome.reply)
        self.assertEqual(
            outcome.trace["decisions"].get("draft_commit"),
            "skipped_wrong_action",
        )

    async def test_explicit_cancel_confirmation_still_cancels(self):
        # The guard must not swallow a genuine cancellation: "أيوه
        # الغيه" still commits the pending cancellation. The agent's
        # cancellation question is in history (the real 4.6 reply),
        # so the message is about the booking, not a stray ack.
        appointment_id = (
            await self._seed_confirmed_booking_and_cancel_draft()
        )
        await self._seed_assistant_message(
            "حامد، معادك المؤكد الثلاثاء 8 ديسمبر 2026 الساعة 10:00 ص"
            " مع د. سارة أحمد، فينير الأسنان، 1500 ريال. تبي ألغيه؟"
            " أكد لي وأنا أنفذ الإلغاء."
        )
        runner = SimpleRunner(
            client=BookInsteadOfCancelClient(self._propose_book_args(hour=9))
        )
        outcome = await run_clinic_turn(
            self.session,
            _input("أيوه الغيه"),
            runner=runner,
            deadline_seconds=30.0,
        )
        rows = await self._appointments()
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0].id), appointment_id)
        self.assertEqual(rows[0].status, "cancelled")
        self.assertIsNotNone(outcome.reply)
        self.assertIn("تم إلغاء", outcome.reply)

    async def test_bare_ack_still_cancels(self):
        # "تمام" alone answers the agent's cancellation question, so
        # it still commits the pending cancellation. The agent's
        # cancellation question is in history (the real 4.6 reply).
        appointment_id = (
            await self._seed_confirmed_booking_and_cancel_draft()
        )
        await self._seed_assistant_message(
            "حامد، معادك المؤكد الثلاثاء 8 ديسمبر 2026 الساعة 10:00 ص"
            " مع د. سارة أحمد، فينير الأسنان، 1500 ريال. تبي ألغيه؟"
            " أكد لي وأنا أنفذ الإلغاء."
        )
        runner = SimpleRunner(
            client=BookInsteadOfCancelClient(self._propose_book_args(hour=9))
        )
        outcome = await run_clinic_turn(
            self.session,
            _input("تمام"),
            runner=runner,
            deadline_seconds=30.0,
        )
        rows = await self._appointments()
        self.assertEqual(rows[0].status, "cancelled")
        self.assertIsNotNone(outcome.reply)
        self.assertIn("تم إلغاء", outcome.reply)


if __name__ == "__main__":
    unittest.main()
