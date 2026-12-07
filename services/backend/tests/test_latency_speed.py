"""Per-turn speed tests (Bug 3, live 2026-12-07).

Hamed: "22 seconds is already a lot. It should reply much faster
than that, because this is a simple agent not doing a complex
operation." The model calls dominate (5-10 s each, often two per
turn: trace 154c0ad6 paid 10,123 ms for round 1 and 7,836 ms for the
grounding regen; trace 0fb1104f paid 7,461 ms for round 1 alone),
while tools are fast (89-625 ms) and the queue is ~1 s.

What these tests guard — the two structural wins, both measurable
without a live model:

* the grounding regen is rebuilt compact: the old regen re-sent the
  full thread (~7-12k tokens) with a generic instruction that never
  said what was wrong. The new regen sends only the failed draft,
  the grounding reason, the tool facts and the patient message
  (typically under 1k chars).
* the booking-rules block (~2.1k chars of the ~7.9k-char system
  prompt) rides only on booking turns — the same topic scoping the
  turn already applies to booking state. A price question's model
  input stays under a char budget.

The model itself is NOT switched (Hamed chose Haiku 5.5) and the
grounding safety net is NOT removed: the regen draft is still
re-checked by the coordinator, and these tests assert the recovery
still works (ungrounded draft -> regen -> fixed draft passes).
"""

import json
import unittest

from app.modules.ai.agents.clinic.grounding import compact_regen_messages
from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.prompts import (
    CLINIC_BASE_SYSTEM_PROMPT,
    CLINIC_BOOKING_RULES,
    compose_system_prompt,
)
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)

BOOKING_MARKER = "الحجز — اقتراح ثم تأكيد"


class CapturingClient:
    """A model client that records every messages/tools list it is sent."""

    model = "test/fake-model-1"

    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []
        self.seen_tools: list = []
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        self.seen_messages.append(list(messages))
        self.seen_tools.append(tools)
        if not self._responses:
            raise AssertionError("script exhausted")
        return self._responses.pop(0)


def _system_text(messages: list[dict]) -> str:
    return "\n".join(
        str(m.get("content") or "")
        for m in messages
        if m.get("role") == "system" and isinstance(m.get("content"), str)
    )


def _chars(content) -> int:
    if isinstance(content, str):
        return len(content)
    return len(json.dumps(content, ensure_ascii=False))


def _input_chars(messages, tools) -> int:
    total = sum(_chars(m.get("content")) for m in messages)
    if tools:
        total += len(json.dumps(tools, ensure_ascii=False))
    return total


class TestBookingPromptScope(unittest.TestCase):
    def test_booking_block_is_byte_identical_to_base_block(self):
        # The scoped removal is a str.replace: if the constant drifts
        # from the block inside the base prompt, the removal silently
        # stops working (fails safe to the full prompt).
        self.assertIn(CLINIC_BOOKING_RULES, CLINIC_BASE_SYSTEM_PROMPT)
        # 2486 (pre-fix) + 341 (cat5-10: mixed-language + other-person
        # rules) + 128 (cancel-confirmation rule) = 2955; +1413 (R3/R4
        # 2026-12-07: priority order (أ)-(د), one-job-per-reply rule,
        # proposal length exception, no-requote price correction) = 4368.
        self.assertEqual(len(CLINIC_BOOKING_RULES), 4368)

    def test_full_prompt_unchanged_when_booking_included(self):
        full = compose_system_prompt(clinic_name="عيادة الاختبار")
        self.assertEqual(
            full, CLINIC_BASE_SYSTEM_PROMPT.format(clinic_name="عيادة الاختبار")
        )
        self.assertIn(BOOKING_MARKER, full)

    def test_slim_prompt_drops_booking_keeps_safety(self):
        slim = compose_system_prompt(
            clinic_name="عيادة الاختبار", include_booking_rules=False
        )
        self.assertNotIn(BOOKING_MARKER, slim)
        self.assertNotIn("propose_change", slim)
        # Never scoped out: the medical boundary and the grounding rules.
        self.assertIn("الحد الطبي", slim)
        self.assertIn("ممنوع تخترع", slim)
        self.assertIn("handover_to_human", slim)
        # ~2.1k chars lighter.
        self.assertLess(len(slim), len(CLINIC_BASE_SYSTEM_PROMPT) - 2000)


class TestPromptBudget(unittest.IsolatedAsyncioTestCase):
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
            "body": "بكام تنظيف الأسنان؟",
            "content_type": "text",
            "channel": "whatsapp",
            "clinic_timezone": "Asia/Riyadh",
        }
        kwargs.update(overrides)
        return TurnInput(**kwargs)

    async def test_price_turn_system_prompt_has_no_booking_rules(self):
        client = CapturingClient(
            [ModelResponse(content="تنظيف الأسنان بـ 200 ريال")]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session, self._input(), runner=runner
        )
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        system = _system_text(client.seen_messages[0])
        self.assertNotIn(BOOKING_MARKER, system)
        self.assertNotIn("propose_change", system)
        # Safety rules still ride on a price turn.
        self.assertIn("الحد الطبي", system)
        self.assertIn("ممنوع تخترع", system)

    async def test_booking_turn_system_prompt_keeps_booking_rules(self):
        client = CapturingClient(
            [ModelResponse(content="تمام، المعاد متاح")]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            # A COMPLETE booking request (service + day): an incomplete
            # one ("عايز أحجز بكرة الساعة 10", no service) is answered
            # deterministically with a clarification question (cat 6.1
            # fix) and never reaches the model.
            self._input(body="عايز أحجز تنظيف بكرة الساعة 10"),
            runner=runner,
        )
        system = _system_text(client.seen_messages[0])
        self.assertIn(BOOKING_MARKER, system)
        self.assertIn("propose_change", system)

    async def test_simple_turn_model_input_under_budget(self):
        # Before Bug 3 the first call carried the full ~7.9k-char
        # system prompt; with booking rules scoped out a simple price
        # turn's whole model input (messages + tool schemas) stays
        # under 20k chars (~8k tokens) in this harness.
        client = CapturingClient(
            [ModelResponse(content="تنظيف الأسنان بـ 200 ريال")]
        )
        runner = SimpleRunner(client=client)
        await run_clinic_turn(self.session, self._input(), runner=runner)
        system = _system_text(client.seen_messages[0])
        self.assertLess(len(system), 6500)
        total = _input_chars(client.seen_messages[0], client.seen_tools[0])
        self.assertLess(total, 20000)


class TestCompactRegen(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    def test_compact_regen_messages_are_small_and_targeted(self):
        messages = compact_regen_messages(
            draft="تنظيف الأسنان بـ 9999 ريال.",
            reason="ungrounded numeral: 9999",
            facts=["تنظيف الأسنان", "200", "30"],
            user_message="بكام تنظيف الأسنان؟",
        )
        total = sum(_chars(m.get("content")) for m in messages)
        self.assertLess(total, 1000)
        text = "\n".join(str(m.get("content") or "") for m in messages)
        # Targeted: the failed draft, the reason, and the true fact.
        self.assertIn("9999", text)
        self.assertIn("ungrounded numeral: 9999", text)
        self.assertIn("200", text)
        self.assertIn("بكام تنظيف الأسنان؟", text)
        # NOT the full thread: no booking block, no medical section.
        self.assertNotIn(BOOKING_MARKER, text)
        self.assertNotIn("الحد الطبي", text)

    async def test_regen_recovers_with_compact_input(self):
        # End to end: round 1 drafts an ungrounded price (9999), the
        # runner regens, and the fixed draft (200, a tool fact) is the
        # reply — the safety net still works, on a compact input.
        client = CapturingClient(
            [
                ModelResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call-1",
                            name="lookup_service",
                            arguments={"query": "تنظيف"},
                        )
                    ],
                    usage={"prompt_tokens": 100, "completion_tokens": 20},
                ),
                ModelResponse(content="تنظيف الأسنان بـ 9999 ريال"),
                ModelResponse(content="تنظيف الأسنان بـ 200 ريال"),
            ]
        )
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            TurnInput(
                tenant_id=TENANT_ID,
                conversation_id=CONVERSATION_ID,
                agent_id=AGENT_ID,
                patient_phone=PATIENT_PHONE,
                patient_name="مريض الاختبار",
                body="بكام تنظيف الأسنان؟",
                content_type="text",
                channel="whatsapp",
                clinic_timezone="Asia/Riyadh",
            ),
            runner=runner,
        )
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        self.assertIsNone(outcome.blocked_reason)
        self.assertEqual(client.calls, 3)
        regen_messages = client.seen_messages[2]
        regen_chars = sum(_chars(m.get("content")) for m in regen_messages)
        # The old regen re-sent the full thread (~15k+ chars here);
        # the compact regen is under 1k.
        self.assertLess(regen_chars, 1000)
        regen_text = "\n".join(
            str(m.get("content") or "") for m in regen_messages
        )
        self.assertIn("9999", regen_text)
        self.assertIn("ungrounded numeral: 9999", regen_text)
        self.assertIn("200", regen_text)
        self.assertNotIn(BOOKING_MARKER, regen_text)
        # The trace keeps the turn's thread, not just the regen input.
        transcript = outcome.trace.get("transcript") or []
        thread_text = "\n".join(
            str(m.get("content") or "") for m in transcript
            if isinstance(m.get("content"), str)
        )
        self.assertIn("بكام تنظيف الأسنان؟", thread_text)


if __name__ == "__main__":
    unittest.main()
