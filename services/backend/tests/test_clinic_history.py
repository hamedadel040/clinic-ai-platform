"""Clinic memory tests — history, pending booking, patient context, style.

The agent used to see every turn as the first one. These tests pin the
fixes: history from the inbox messages table reaches the runner, the
booking being collected survives across turns, the appointment in focus
is surfaced, the patient line is digit-free, and the clinic's dialect /
greeting feed the prompt.
"""

import unittest
import uuid
from datetime import UTC

from app.modules.ai.agents.clinic.history import load_history
from app.modules.ai.agents.clinic.runner import AgentRunResult, SimpleRunner
from app.modules.ai.agents.clinic.state import set_last_appointment, set_pending_booking
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from app.modules.conversations.models import Message
from app.modules.ai.agents.clinic.llm import ModelResponse
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)
from tests.test_clinic_turn import FakeRunner


async def _store(session, *, direction, sender_type, body, content_type="text"):
    row = Message(
        tenant_id=TENANT_ID,
        conversation_id=CONVERSATION_ID,
        direction=direction,
        sender_type=sender_type,
        body=body,
        content_type=content_type,
    )
    session.add(row)
    await session.flush()
    return row


class TestHistoryLoading(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_loads_oldest_first_and_excludes_current(self):
        first = await _store(self.session, direction="inbound", sender_type="customer", body="عايز فينير")
        await _store(self.session, direction="outbound", sender_type="ai", body="تمام، أنهو يوم؟")
        current = await _store(self.session, direction="inbound", sender_type="customer", body="بكرة")
        await self.session.commit()
        history = await load_history(
            self.session, TENANT_ID, CONVERSATION_ID, exclude_message_id=current.id
        )
        self.assertEqual(
            history,
            [
                {"role": "user", "content": "عايز فينير"},
                {"role": "assistant", "content": "تمام، أنهو يوم؟"},
            ],
        )
        self.assertNotIn(first.id, [current.id])

    async def test_empty_thread_has_no_history(self):
        self.assertEqual(await load_history(self.session, TENANT_ID, CONVERSATION_ID), [])

    async def test_voice_without_text_becomes_placeholder(self):
        await _store(
            self.session, direction="inbound", sender_type="customer",
            body=None, content_type="voice",
        )
        await self.session.commit()
        history = await load_history(self.session, TENANT_ID, CONVERSATION_ID)
        self.assertEqual(history, [{"role": "user", "content": "[رسالة صوتية]"}])


class CapturingRunner:
    """Fake runner that records the kwargs the turn passed (incl. history)."""

    client = None

    def __init__(self, result):
        self._result = result
        self.kwargs = None

    async def run(self, session, tenant_id, **kwargs):
        self.kwargs = kwargs
        return self._result


class TestTurnMemory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    def _input(self, **overrides):
        kwargs = {
            "tenant_id": TENANT_ID,
            "conversation_id": CONVERSATION_ID,
            "agent_id": AGENT_ID,
            "patient_phone": PATIENT_PHONE,
            "patient_name": "مريض الاختبار",
            "body": "بكرة الساعة 5",
            "content_type": "text",
            "channel": "whatsapp",
        }
        kwargs.update(overrides)
        return TurnInput(**kwargs)

    async def test_history_reaches_runner(self):
        await _store(self.session, direction="inbound", sender_type="customer", body="عايز فينير")
        await _store(self.session, direction="outbound", sender_type="ai", body="تمام، أنهو يوم؟")
        await self.session.commit()
        runner = CapturingRunner(AgentRunResult(content="تمام"))
        await run_clinic_turn(self.session, self._input(), runner=runner)
        history = runner.kwargs["history"]
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0], {"role": "user", "content": "عايز فينير"})
        self.assertEqual(history[1], {"role": "assistant", "content": "تمام، أنهو يوم؟"})

    async def test_pending_booking_survives_in_context(self):
        await set_pending_booking(
            self.session,
            TENANT_ID,
            CONVERSATION_ID,
            {"service_id": str(self.seed["veneer"].id), "doctor_id": None, "date": "2026-12-06"},
        )
        await self.session.commit()
        runner = CapturingRunner(AgentRunResult(content="تمام"))
        await run_clinic_turn(self.session, self._input(), runner=runner)
        context = runner.kwargs["context_lines"]
        self.assertIn("الحجز الجاري تجميعه", context)
        self.assertIn("فينير الأسنان", context)
        # Digit-free: no date digits may leak into the context.
        self.assertNotIn("2026", context)
        self.assertNotIn("12-06", context)

    async def test_appointment_in_focus_surfaced(self):
        from app.modules.ai.agents.clinic.tools import appointments as appts
        from app.modules.ai.agents.clinic.tools._shared import ToolContext

        ctx = ToolContext(
            session=self.session,
            tenant_id=TENANT_ID,
            clinic=self.seed["clinic"],
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
        )
        day = next_weekday_at(10, 0)
        booked = await appts._book_appointment(
            ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=day.astimezone(UTC).isoformat(),
        )
        self.assertEqual(booked["status"], "confirmed")
        await self.session.commit()
        runner = CapturingRunner(AgentRunResult(content="تمام"))
        await run_clinic_turn(self.session, self._input(body="ألغي المعاد"), runner=runner)
        context = runner.kwargs["context_lines"]
        self.assertIn("المعاد المحجوز والمؤكد:", context)
        self.assertIn("تنظيف الأسنان", context)

    async def test_first_time_patient_line(self):
        runner = CapturingRunner(AgentRunResult(content="تمام"))
        await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertIn("دي أول مرة المريض ده يتواصل.", runner.kwargs["context_lines"])

    async def test_model_handover_reason_surfaces(self):
        runner = FakeRunner(
            AgentRunResult(content="حد من الفريق هيكمل معاك", handover_reason="customer_request")
        )
        outcome = await run_clinic_turn(self.session, self._input(), runner=runner)
        self.assertEqual(outcome.handover_reason, "customer_request")


class FakeClient:
    """Model client that returns scripted responses and records messages."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.messages_seen = []
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        self.messages_seen = messages
        return self._responses.pop(0)


class TestRunnerMemoryAndStyle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def _run(self, client, **kwargs):
        from app.modules.ai.agents.clinic.runner import SimpleRunner

        runner = SimpleRunner(client=client)
        return await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message="بكام الفينير؟",
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
            **kwargs,
        )

    async def test_history_inserted_before_current_message(self):
        client = FakeClient([ModelResponse(content="الفينير متاح عندنا")])
        result = await self._run(
            client,
            history=[
                {"role": "user", "content": "عايز فينير"},
                {"role": "assistant", "content": "تمام"},
            ],
        )
        roles = [m["role"] for m in client.messages_seen]
        # History still rides before the current message; the tail is
        # the current user message plus the prefetch's fabricated tool
        # round (assistant call + tool result) for "بكام الفينير؟".
        self.assertEqual(roles[-3:], ["user", "assistant", "tool"])
        self.assertEqual(client.messages_seen[-3]["content"], "بكام الفينير؟")
        self.assertEqual(client.messages_seen[-5]["content"], "عايز فينير")
        self.assertEqual(client.messages_seen[-4]["content"], "تمام")
        self.assertEqual(result.content, "الفينير متاح عندنا")

    async def test_egyptian_dialect_and_greeting_from_clinic(self):
        clinic = self.seed["clinic"]
        clinic.dialect = "egyptian"
        clinic.greeting = "أهلًا بيك في عيادتنا"
        client = FakeClient([ModelResponse(content="تمام")])
        await self._run(client)
        system = client.messages_seen[0]["content"]
        self.assertIn("مصرية ودودة", system)
        self.assertIn("أهلًا بيك في عيادتنا", system)

    async def test_empty_draft_reasked_once(self):
        client = FakeClient(
            [ModelResponse(content=None), ModelResponse(content="أهلًا بيك")]
        )
        result = await self._run(client)
        self.assertEqual(client.calls, 2)
        self.assertEqual(result.content, "أهلًا بيك")

    async def test_empty_draft_after_reask_is_none(self):
        client = FakeClient([ModelResponse(content=None), ModelResponse(content=None)])
        result = await self._run(client)
        self.assertIsNone(result.content)

    async def test_deadline_stops_new_calls(self):
        import asyncio

        class SlowClient:
            def __init__(self):
                self.calls = 0

            async def complete(self, messages, tools=None, *, timeout=45.0):
                self.calls += 1
                await asyncio.sleep(0.2)
                from app.modules.ai.agents.clinic.llm import ToolCall

                return ModelResponse(
                    content="",
                    tool_calls=[ToolCall(id="1", name="search_services", arguments={"query": "فينير"})],
                )

        client = SlowClient()
        result = await self._run(client, timeout_seconds=0.25)
        # First call burned the budget; the loop must not start a second.
        self.assertLessEqual(client.calls, 2)
        self.assertIsNone(result.content)


if __name__ == "__main__":
    unittest.main()
