"""Clinic context-scope tests — greeting repetition + unprompted booking talk.

Live bugs 2026-12-06 (Hamed): the agent re-introduced itself ("هلا
والله، أنا نور من عيادة ...") on EVERY reply, and it proposed / booked
slots the patient never asked about — a price question asked while a
booking was being collected came back with a 9:00 AM proposal, and a
stray "تمام" committed a booking nobody confirmed. Root causes, all in
the model INPUT:

* the greeting line rode an identical system prompt every turn, and the
  persona says "introduce yourself in the first reply" — the model
  read "first reply" as "the start of MY reply";
* a stale pending_booking / draft was injected into the system context
  on EVERY turn, and the prefetch treated its mere existence as "a
  booking being continued", pulling fresh slots for price questions;
* a bare ack ("تمام") committed the awaiting draft whatever the agent's
  last reply had been.

These tests assert on the model INPUT (the composed system prompt, the
context lines, the prefetched tool calls) and on the turn outcome — a
scripted model stands in for the live one, so a failing test means the
CODE fed the model the wrong input, not that the model misbehaved.
"""

import unittest
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.modules.ai.agents.clinic import booking_flow
from app.modules.ai.agents.clinic.llm import ModelResponse
from app.modules.ai.agents.clinic.models import Appointment
from app.modules.ai.agents.clinic.prefetch import run_prefetch
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.state import (
    get_booking_draft,
    set_pending_booking,
)
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from app.modules.conversations.models import Message
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)

GREETING = "هلا والله، أنا نور من عيادة الاختبار"
PERSONA = (
    "اسمك نور. أنتِ موظفة استقبال في عيادة الاختبار. تتحدثين باللهجة "
    "السعودية بأسلوب ودود ومهذب ومختصر. عرّفي عن نفسك باسمك نور في أول "
    "رد حتمًا قبل أي شيء آخر."
)


class CapturingClient:
    """A model client that records every messages list it is sent."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        self.seen_messages.append(list(messages))
        if not self._responses:
            raise AssertionError("eval script exhausted")
        return self._responses.pop(0)


def _system_text(messages: list[dict]) -> str:
    """All system-role content of one model call, joined."""
    return "\n".join(
        str(m.get("content") or "")
        for m in messages
        if m.get("role") == "system" and isinstance(m.get("content"), str)
    )


def _context_text(messages: list[dict]) -> str:
    """The system-owned context block of one model call ("سياق النظام").

    Kept separate from the base prompt: the base rules themselves
    mention the booking state ("الحجز الجاري تجميعه ... بيظهر في
    السياق بس لما ..."), so asserting on the whole system text would
    match the rule, not the injected state.
    """
    for m in messages:
        content = m.get("content")
        if (
            m.get("role") == "system"
            and isinstance(content, str)
            and content.startswith("سياق النظام")
        ):
            return content
    return ""


class TestContextScope(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        clinic = self.seed["clinic"]
        clinic.greeting = GREETING
        clinic.persona_prompt = PERSONA
        await self.session.flush()

    async def asyncTearDown(self):
        await self.session.close()

    def _input(self, **overrides):
        kwargs = {
            "tenant_id": TENANT_ID,
            "conversation_id": CONVERSATION_ID,
            "agent_id": AGENT_ID,
            "patient_phone": PATIENT_PHONE,
            "patient_name": "مريض الاختبار",
            "body": "بكام تنظيف الأسنان؟",
            "content_type": "text",
            "channel": "whatsapp",
            "clinic_timezone": "Asia/Riyadh",
        }
        kwargs.update(overrides)
        return TurnInput(**kwargs)

    async def _store_history(self, patient_text: str, agent_text: str):
        now = datetime.now(UTC)
        self.session.add(
            Message(
                tenant_id=TENANT_ID,
                conversation_id=CONVERSATION_ID,
                direction="inbound",
                sender_type="customer",
                body=patient_text,
                content_type="text",
                created_at=now,
            )
        )
        self.session.add(
            Message(
                tenant_id=TENANT_ID,
                conversation_id=CONVERSATION_ID,
                direction="outbound",
                sender_type="ai",
                body=agent_text,
                content_type="text",
                created_at=now + timedelta(seconds=10),
            )
        )
        await self.session.commit()

    async def _set_pending_and_draft(self):
        """A cleaning booking being collected + a 9:00 proposal waiting.

        Returns (pending, draft): direct run_prefetch calls must pass
        them explicitly — run_prefetch does NOT load the pending state
        itself, so calling it without them tests nothing about the
        pending state (both earlier direct-prefetch tests were
        vacuous for exactly this reason).
        """
        pending = {
            "service_id": str(self.seed["cleaning"].id),
            "doctor_id": None,
            "date": next_weekday_at(10, 0).date().isoformat(),
        }
        await set_pending_booking(
            self.session,
            TENANT_ID,
            CONVERSATION_ID,
            pending,
        )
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
            starts_at=next_weekday_at(9, 0).isoformat(),
            appointment_id=None,
            price=200,
            currency="SAR",
        )
        await booking_flow.store_draft(
            self.session, TENANT_ID, CONVERSATION_ID, draft
        )
        await self.session.commit()
        return pending, draft

    async def _confirmed_bookings(self) -> list:
        rows = (
            await self.session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == TENANT_ID,
                    Appointment.patient_phone == PATIENT_PHONE,
                    Appointment.status == "confirmed",
                )
            )
        ).scalars().all()
        return list(rows)

    # --- greeting: first reply only -----------------------------------

    async def test_first_turn_system_prompt_has_greeting(self):
        client = CapturingClient(
            [ModelResponse(content="تنظيف الأسنان بـ 200 ريال")]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        system = _system_text(client.seen_messages[0])
        self.assertIn("جملة الترحيب بتاعتك", system)
        self.assertIn(GREETING, system)

    async def test_second_turn_system_prompt_has_no_greeting(self):
        await self._store_history(
            "عايز تنظيف", "هلا والله، أنا نور من عيادة الاختبار — تحب تحجز امتى؟"
        )
        client = CapturingClient(
            [ModelResponse(content="تنظيف الأسنان بـ 200 ريال")]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        system = _system_text(client.seen_messages[0])
        self.assertNotIn("جملة الترحيب بتاعتك", system)
        self.assertNotIn(GREETING, system)

    # --- booking state: scoped to booking turns -----------------------

    async def test_price_question_with_pending_booking_hides_booking_state(self):
        await self._set_pending_and_draft()
        # The last agent reply was a price answer, not a proposal.
        await self._store_history("بكام الفينير؟", "فينير الأسنان بـ 1500 ريال.")
        client = CapturingClient(
            [ModelResponse(content="تنظيف الأسنان بـ 200 ريال")]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        # The price answer passes through, with no booking volunteered.
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        self.assertEqual(await self._confirmed_bookings(), [])
        # The model input carries no booking state at all.
        context = _context_text(client.seen_messages[0])
        self.assertNotIn("الحجز الجاري تجميعه", context)
        self.assertNotIn("معروض للتأكيد", context)
        names = [c.get("name") for c in outcome.tool_calls_made]
        self.assertNotIn("get_free_slots", names)
        self.assertNotIn("propose_change", names)

    async def test_booking_question_with_pending_booking_keeps_state(self):
        # Pending booking only — no draft: a booking question must
        # still see the booking being collected (a draft awaiting here
        # would be CONFIRMED by the "احجز" in the question instead).
        await set_pending_booking(
            self.session,
            TENANT_ID,
            CONVERSATION_ID,
            {
                "service_id": str(self.seed["cleaning"].id),
                "doctor_id": None,
                "date": next_weekday_at(10, 0).date().isoformat(),
            },
        )
        await self.session.commit()
        await self._store_history("بكام الفينير؟", "فينير الأسنان بـ 1500 ريال.")
        client = CapturingClient(
            [ModelResponse(content="تمام، المعاد متاح")]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            self._input(body="عايز أحجز بكرة الساعة 10"),
            runner=runner,
        )
        context = _context_text(client.seen_messages[0])
        self.assertIn("الحجز الجاري تجميعه", context)
        names = [c.get("name") for c in outcome.tool_calls_made]
        self.assertIn("get_free_slots", names)

    async def test_hours_question_naming_a_day_gets_no_slots(self):
        pending, _draft = await self._set_pending_and_draft()
        ctx = ToolContext(
            session=self.session,
            tenant_id=TENANT_ID,
            clinic=self.seed["clinic"],
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
        )
        items = await run_prefetch(
            ctx,
            user_message="بكام التنظيف بكرة؟",
            pending_booking=pending,
        )
        self.assertEqual([i["name"] for i in items], ["lookup_service"])

    # --- the stale-draft commit hazard ---------------------------------

    async def test_bare_ack_after_price_answer_does_not_commit_stale_draft(self):
        await self._set_pending_and_draft()
        await self._store_history("بكام الفينير؟", "فينير الأسنان بـ 1500 ريال.")
        client = CapturingClient([ModelResponse(content="تمام، في خدمتك.")])
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session, self._input(body="تمام"), runner=runner
        )
        # The turn went to the model (no code commit) and nothing booked.
        self.assertEqual(client.calls, 1)
        self.assertEqual(outcome.reply, "تمام، في خدمتك.")
        self.assertEqual(await self._confirmed_bookings(), [])
        self.assertIsNotNone(
            await get_booking_draft(self.session, TENANT_ID, CONVERSATION_ID)
        )

    async def test_bare_ack_after_proposal_commits(self):
        await self._set_pending_and_draft()
        await self._store_history(
            "عايز تنظيف بكرة الساعة 9",
            "معادك المقترح تنظيف الأسنان — تحب أكّده؟",
        )
        client = CapturingClient([])
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session, self._input(body="تمام"), runner=runner
        )
        # The commit runs in code: no model call at all.
        self.assertEqual(client.calls, 0)
        self.assertIn("تم تأكيد حجزك", outcome.reply or "")
        bookings = await self._confirmed_bookings()
        self.assertEqual(len(bookings), 1)
        self.assertEqual(bookings[0].service_name, "تنظيف الأسنان")

    async def test_explicit_confirm_after_price_answer_commits(self):
        await self._set_pending_and_draft()
        await self._store_history("بكام الفينير؟", "فينير الأسنان بـ 1500 ريال.")
        client = CapturingClient([])
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session, self._input(body="تمام، أكّد المعاد"), runner=runner
        )
        self.assertEqual(client.calls, 0)
        self.assertIn("تم تأكيد حجزك", outcome.reply or "")
        self.assertEqual(len(await self._confirmed_bookings()), 1)

    # --- prefetch: the message names the service, not the pending -----

    # --- queued backlog: answer the latest message first -----------

    async def _store_queued(self, bodies: list[str]):
        """Inbound user messages with no assistant reply after them."""
        now = datetime.now(UTC)
        for index, body in enumerate(bodies):
            self.session.add(
                Message(
                    tenant_id=TENANT_ID,
                    conversation_id=CONVERSATION_ID,
                    direction="inbound",
                    sender_type="customer",
                    body=body,
                    content_type="text",
                    created_at=now - timedelta(seconds=300 - index * 100),
                )
            )
        await self.session.commit()

    async def test_queued_backlog_line_answers_latest_first(self):
        # Live bug 2026-12-07: three questions queued while the thread
        # was blocked, then a fourth (the trigger). The model saw the
        # unanswered questions in history and answered the OLDEST
        # instead of the latest. The turn must now carry a backlog line
        # telling it the earlier messages are context only — and the
        # final user message must still be the latest one.
        queued = ["بكام تنظيف الأسنان؟", "والفينير بكام؟", "فيه خصم على التنظيف؟"]
        await self._store_queued(queued)
        latest = "ممكن رقم جوال الدكتور؟"
        client = CapturingClient([ModelResponse(content="تمام، في خدمتك.")])
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session, self._input(body=latest), runner=runner
        )
        self.assertEqual(client.calls, 1)
        messages = client.seen_messages[0]
        context = _context_text(messages)
        backlog_line = (
            "فيه رسائل من المريض فوق لسه متردش عليها — جاوب على آخر رسالة الأول، والرسائل اللي قبلها سياق بس."
        )
        self.assertIn(backlog_line, context)
        # Digit-free, like every other context line: a numeral here
        # would be an ungrounded numeral the moment the model repeats it.
        line = next(l for l in context.splitlines() if "جاوب على آخر" in l)
        self.assertFalse(any(ch.isdigit() for ch in line))
        # The queued questions ride history, in order — and the final
        # user message is the latest one, not the backlog.
        user_texts = [
            m.get("content") for m in messages if m.get("role") == "user"
        ]
        self.assertEqual(user_texts, queued + [latest])
        self.assertEqual(messages[-1]["role"], "user")
        self.assertEqual(messages[-1]["content"], latest)
        self.assertEqual(outcome.reply, "تمام، في خدمتك.")

    async def test_no_backlog_line_when_assistant_replied_last(self):
        # History ends with an assistant reply: nothing is queued, so
        # no backlog line may appear.
        await self._store_history("بكام الفينير؟", "فينير الأسنان بـ 1500 ريال.")
        client = CapturingClient(
            [ModelResponse(content="تنظيف الأسنان بـ 200 ريال")]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        context = _context_text(client.seen_messages[0])
        self.assertNotIn("جاوب على آخر رسالة الأول", context)
        self.assertNotIn("لسه متردش عليها", context)

    async def test_prefetch_service_resolution_prefers_message(self):
        pending, _draft = await self._set_pending_and_draft()
        ctx = ToolContext(
            session=self.session,
            tenant_id=TENANT_ID,
            clinic=self.seed["clinic"],
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
        )
        items = await run_prefetch(
            ctx,
            user_message="بكام الفينير؟",
            pending_booking=pending,
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "lookup_service")
        services = items[0]["outcome"]["result"]["services"]
        self.assertEqual(len(services), 1)
        self.assertEqual(services[0]["name"], "فينير الأسنان")
