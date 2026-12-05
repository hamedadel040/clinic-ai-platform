"""Deterministic pre-fetch tests — the latency fix for model rounds.

A price question used to cost 2 model calls (search, then answer) and
a booking proposal 3-4 (search, slots, propose, answer). The prefetch
runs the deterministic lookups server-side before the first model call,
so the model answers (or proposes) in one round fewer — with the same
real tool results, so grounding and the verifier see the same facts.
Nothing here writes patient-facing text: the reply is still composed
live by the model.
"""

import unittest
from datetime import UTC, date, datetime, timedelta

from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.prefetch import (
    has_booking_intent,
    match_service,
    parse_day,
    run_prefetch,
)
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


def _next_weekday(target: int) -> date:
    """The next date (strictly future) with this weekday."""
    today = datetime.now(UTC).date()
    delta = (target - today.weekday()) % 7 or 7
    return today + timedelta(days=delta)


class _FakeClient:
    """Returns scripted responses; records the messages of each call."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        self.seen_messages.append(list(messages))
        return self._responses.pop(0)


class TestPrefetchMatching(unittest.TestCase):
    def setUp(self):
        # Fake service rows (name only matters for matching).
        class Service:
            def __init__(self, name):
                self.name = name

        self.veneer = Service("فينير الأسنان")
        self.cleaning = Service("تنظيف الأسنان")
        self.services = [self.veneer, self.cleaning]

    def test_distinctive_word_matches_service(self):
        self.assertIs(match_service("بكام الفينير؟", self.services), self.veneer)
        self.assertIs(match_service("بكام تنظيف الأسنان؟", self.services), self.cleaning)
        # Definite article glued on still matches ("الفينير").
        self.assertIs(match_service("عايز الفينير", self.services), self.veneer)

    def test_shared_word_matches_nothing(self):
        # "الأسنان" is in both service names — it identifies neither.
        self.assertIsNone(match_service("بكام الأسنان؟", self.services))
        self.assertIsNone(match_service("عندي مشكلة في الأسنان", self.services))

    def test_location_question_does_not_match_a_service(self):
        # "فين" is a substring of "فينير" but not the word itself: a
        # location question must not prefetch veneer facts.
        self.assertIsNone(match_service("مكانكم فين؟", self.services))
        self.assertIsNone(match_service("فين مكانكم؟", self.services))

    def test_two_services_mentioned_is_ambiguous(self):
        self.assertIsNone(match_service("عايز فينير وتنظيف", self.services))

    def test_empty_or_greeting_matches_nothing(self):
        self.assertIsNone(match_service("", self.services))
        self.assertIsNone(match_service("السلام عليكم", self.services))

    def test_booking_intent_words(self):
        self.assertTrue(has_booking_intent("عايز أحجز فينير بكرة"))
        self.assertTrue(has_booking_intent("فيه موعد متاح؟"))
        self.assertTrue(has_booking_intent("عايز معاد بكرة"))
        self.assertFalse(has_booking_intent("بكام الفينير؟"))
        self.assertFalse(has_booking_intent("بتفتحوا امتى؟"))

    def test_parse_day_relative_words(self):
        now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)  # a Saturday
        self.assertEqual(parse_day("عايز أحجز بكرة", now=now), "2026-12-06")
        self.assertEqual(parse_day("عايز أحجز بكره", now=now), "2026-12-06")
        self.assertEqual(parse_day("النهارده", now=now), "2026-12-05")
        self.assertEqual(parse_day("بعد بكرة", now=now), "2026-12-07")
        self.assertEqual(parse_day("احجز 2026-12-10", now=now), "2026-12-10")

    def test_parse_day_weekday_is_ambiguous(self):
        # "السبت" on a Saturday could mean today or next week: no prefetch.
        now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
        self.assertIsNone(parse_day("عايز أحجز السبت", now=now))
        self.assertIsNone(parse_day("السلام عليكم", now=now))


class TestPrefetchRunsTools(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    def _ctx(self):
        return ToolContext(
            session=self.session,
            tenant_id=TENANT_ID,
            clinic=self.seed["clinic"],
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
        )

    async def test_price_question_prefetches_search_only(self):
        items = await run_prefetch(self._ctx(), user_message="بكام الفينير؟")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "search_services")
        self.assertEqual(items[0]["outcome"]["status"], "ok")
        services = items[0]["outcome"]["result"]["services"]
        self.assertEqual(len(services), 1)
        self.assertEqual(services[0]["name"], "فينير الأسنان")
        # SQLite stores the seeded price as 1500 (Postgres Numeric
        # would render "1500.00"); the value is what matters.
        self.assertEqual(services[0]["price"], "1500")

    async def test_booking_prefetches_search_and_slots(self):
        monday = _next_weekday(0)
        items = await run_prefetch(
            self._ctx(), user_message="عايز أحجز فينير بكرة الساعة 10"
        )
        # "بكرة" is tomorrow: the seeded clinic is closed Sundays, so
        # slots may be empty — but the search must be there, and when
        # the day is open the slots call follows it.
        self.assertEqual(items[0]["name"], "search_services")
        self.assertEqual(items[0]["outcome"]["status"], "ok")
        # With an explicitly open day the slots call is prefetched too.
        items = await run_prefetch(
            self._ctx(),
            user_message="عايز أحجز فينير",
            pending_booking={
                "service_id": str(self.seed["veneer"].id),
                "date": monday.isoformat(),
            },
        )
        self.assertEqual([item["name"] for item in items], ["search_services", "get_free_slots"])
        slots = items[1]["outcome"]["result"]
        self.assertTrue(slots["days"])
        self.assertTrue(slots["days"][0]["slots"])

    async def test_greeting_and_location_prefetch_nothing(self):
        self.assertEqual(await run_prefetch(self._ctx(), user_message="السلام عليكم"), [])
        self.assertEqual(await run_prefetch(self._ctx(), user_message="مكانكم فين؟"), [])
        self.assertEqual(await run_prefetch(self._ctx(), user_message=""), [])

    async def test_unknown_service_prefetches_nothing(self):
        self.assertEqual(await run_prefetch(self._ctx(), user_message="بكام تقويم؟"), [])

    async def test_prefetch_never_raises(self):
        items = await run_prefetch(
            self._ctx(),
            user_message="عايز أحجز",
            pending_booking={"service_id": "not-a-uuid", "date": "not-a-date"},
        )
        self.assertEqual(items, [])


class TestPrefetchRunnerIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_price_question_is_one_model_call(self):
        # The fake answers directly: with the prefetch it has the price
        # in the transcript before its first (only) call.
        client = _FakeClient(
            [ModelResponse(content="الفينير بـ 1500 ريال", usage={"prompt_tokens": 10, "completion_tokens": 5})]
        )
        runner = SimpleRunner(client=client)
        result = await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message="بكام الفينير؟",
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
        )
        self.assertEqual(client.calls, 1)
        self.assertEqual(result.content, "الفينير بـ 1500 ريال")
        # The transcript the model saw already carried the search result.
        first_messages = client.seen_messages[0]
        tool_results = [m for m in first_messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_results), 1)
        self.assertIn("1500", tool_results[0]["content"])
        # ...and the fact is in the ledger, so grounding sees it.
        self.assertEqual(len(result.tool_calls_made), 1)
        self.assertEqual(result.tool_calls_made[0]["name"], "search_services")
        self.assertGreaterEqual(result.timings["prefetch_s"], 0.0)

    async def test_booking_continuation_sees_slots_before_first_call(self):
        monday = _next_weekday(0)
        client = _FakeClient(
            [ModelResponse(content="تمام، المعاد متاح", usage={"prompt_tokens": 10, "completion_tokens": 5})]
        )
        runner = SimpleRunner(client=client)
        result = await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message="أيوه",
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
            pending_booking={
                "service_id": str(self.seed["veneer"].id),
                "date": monday.isoformat(),
            },
        )
        self.assertEqual(client.calls, 1)
        tool_results = [m for m in client.seen_messages[0] if m.get("role") == "tool"]
        self.assertEqual(len(tool_results), 2)
        self.assertIn("get_free_slots", str(client.seen_messages[0]))
        self.assertEqual(result.content, "تمام، المعاد متاح")

    async def test_location_question_gets_no_prefetch(self):
        seen: list[list[dict]] = []

        class _AnswerClient:
            async def complete(self, messages, tools=None, *, timeout=45.0):
                seen.append(list(messages))
                return ModelResponse(content="عنواننا الرياض")

        runner = SimpleRunner(client=_AnswerClient())
        result = await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message="مكانكم فين؟",
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
        )
        self.assertEqual(result.timings["tools"], [])
        # No prefetched tool result rides the transcript.
        tool_results = [m for m in seen[0] if m.get("role") == "tool"]
        self.assertEqual(tool_results, [])
        self.assertEqual(result.content, "عنواننا الرياض")


if __name__ == "__main__":
    unittest.main()
