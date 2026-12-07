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
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.prefetch import (
    has_booking_intent,
    match_service,
    parse_day,
    run_prefetch,
)
from app.modules.ai.agents.clinic.runner import (
    SimpleRunner,
    _booking_proposal_missing,
)
from app.modules.ai.agents.clinic.verify import proposal_presented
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
        self.assertEqual(items[0]["name"], "lookup_service")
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
        self.assertEqual(items[0]["name"], "lookup_service")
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
        self.assertEqual([item["name"] for item in items], ["lookup_service", "get_free_slots"])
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
        self.assertEqual(result.tool_calls_made[0]["name"], "lookup_service")
        self.assertGreaterEqual(result.timings["prefetch_s"], 0.0)

    async def test_booking_continuation_sees_slots_before_first_call(self):
        monday = _next_weekday(0)
        client = _FakeClient(
            [ModelResponse(content="تمام، المعاد متاح", usage={"prompt_tokens": 10, "completion_tokens": 5})]
        )
        runner = SimpleRunner(client=client)
        # A bare "أيوه" is a booking continuation ONLY because the
        # agent's last reply asked about booking ("تحب أحجز لك؟") —
        # pending_booking alone no longer counts (live bug 2026-12-06:
        # a stale pending made every turn prefetch slots and propose a
        # booking unprompted). The history carries that question.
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
            history=[
                {"role": "user", "content": "عايز فينير بكرة"},
                {"role": "assistant", "content": "تحب أحجز لك فينير بكرة الساعة 10؟"},
            ],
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


class TestBookingProposalMissing(unittest.TestCase):
    """Trigger logic for the booking-proposal nudge (pure function)."""

    def _slots_call(self):
        return {
            "name": "get_free_slots",
            "status": "ok",
            "result": {
                "days": [
                    {
                        "date": "2026-12-07",
                        "slots": [{"starts_at": "2026-12-07T09:00:00+03:00"}],
                    }
                ]
            },
        }

    def test_slots_without_proposal_triggers(self):
        self.assertTrue(
            _booking_proposal_missing(
                "أبغى أحجز تنظيف أسنان يوم الاثنين",
                None,
                [self._slots_call()],
                "التنظيف سعره 200 ريال، والمتاح يوم الاثنين الساعة 9:00 ص.",
            )
        )

    def test_draft_without_a_time_does_not_trigger(self):
        # A holding reply ("المعاد متاح") offers no slot: forcing a
        # proposal would pick a slot the patient never chose.
        self.assertFalse(
            _booking_proposal_missing(
                "أبغى أحجز تنظيف أسنان يوم الاثنين",
                None,
                [self._slots_call()],
                "تمام، المعاد متاح.",
            )
        )

    def test_time_preference_question_triggers(self):
        # Live book-slot failure: the model asked "morning or evening?"
        # instead of proposing, even though slots were in hand.
        self.assertTrue(
            _booking_proposal_missing(
                "عايز أحجز تنظيف بكرة",
                None,
                [self._slots_call()],
                "التنظيف متاح بكرة، تفضّل وقت الصبح ولا بالليل؟",
            )
        )

    def test_non_time_question_does_not_trigger(self):
        self.assertFalse(
            _booking_proposal_missing(
                "عايز أحجز تنظيف بكرة",
                None,
                [self._slots_call()],
                "تحب دكتور معين؟",
            )
        )

    def test_morning_statement_without_question_does_not_trigger(self):
        # A statement, not a question: out of scope for this trigger.
        self.assertFalse(
            _booking_proposal_missing(
                "عايز أحجز تنظيف بكرة",
                None,
                [self._slots_call()],
                "المعاد متاح الصبح.",
            )
        )

    def test_draft_claiming_a_booking_does_not_trigger(self):
        # A false confirmation ("تم الحجز") is for the verifier to
        # block, not for the nudge to convert into a proposal.
        self.assertFalse(
            _booking_proposal_missing(
                "احجزلي فينير بكرة الساعة 10",
                None,
                [self._slots_call()],
                "تم الحجز! معادك بكرة الساعة 10.",
            )
        )

    def test_proposal_already_made_does_not_trigger(self):
        calls = [
            self._slots_call(),
            {"name": "propose_change", "status": "ok", "result": {}},
        ]
        self.assertFalse(
            _booking_proposal_missing(
                "أبغى أحجز تنظيف أسنان يوم الاثنين",
                None,
                calls,
                "المتاح يوم الاثنين الساعة 9:00 ص.",
            )
        )

    def test_no_slots_does_not_trigger(self):
        calls = [
            {
                "name": "get_free_slots",
                "status": "ok",
                "result": {"days": [{"date": "2026-12-07", "slots": []}]},
            }
        ]
        self.assertFalse(
            _booking_proposal_missing(
                "أبغى أحجز تنظيف أسنان يوم الاثنين",
                None,
                calls,
                "المتاح يوم الاثنين الساعة 9:00 ص.",
            )
        )

    def test_not_a_booking_turn_does_not_trigger(self):
        self.assertFalse(
            _booking_proposal_missing(
                "بكام الفينير؟",
                None,
                [self._slots_call()],
                "الفينير بـ 1500 ريال.",
            )
        )


class TestBookingProposalNudge(unittest.IsolatedAsyncioTestCase):
    """The runner nudges a booking turn that answers in text only.

    Live smoke eval 2026-12-06: the booking turn's prefetch handed
    the model the service price and free slots, the model offered a
    slot in text, and propose_change was never called — so no draft
    existed for the patient to confirm. The runner now fires one
    extra round with an explicit instruction when a booking turn has
    slots in hand but no proposal.
    """

    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    def _slot_9am_iso(self):
        # The next working day at 09:00 (never today: the prefetch
        # weekday resolver skips slots when the named weekday IS today,
        # so a hardcoded "Monday" makes this test fail every Monday).
        return next_weekday_at(9, 0).isoformat()

    @staticmethod
    def _slot_day_name() -> str:
        names = (
            "الاثنين",
            "الثلاثاء",
            "الأربعاء",
            "الخميس",
            "الجمعة",
            "السبت",
            "الأحد",
        )
        return names[next_weekday_at(9, 0).weekday()]

    def _propose_args(self):
        return {
            "kind": "book",
            "patient_name": "مريض الاختبار",
            "service_id": str(self.seed["cleaning"].id),
            "starts_at": self._slot_9am_iso(),
            "doctor_id": str(self.seed["doctor"].id),
        }

    async def test_text_only_offer_gets_nudged_into_propose_change(self):
        day = self._slot_day_name()
        client = _FakeClient(
            [
                ModelResponse(
                    content=(
                        "التنظيف سعره 200 ريال، والمتاح يوم "
                        f"{day} الساعة 9:00 ص. تحب أحجز لك؟"
                    )
                ),
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="call-propose",
                            name="propose_change",
                            arguments=self._propose_args(),
                        )
                    ]
                ),
                ModelResponse(
                    content=(
                        "تمام، معادك المقترح تنظيف الأسنان يوم "
                        f"{day} الساعة 9:00 ص مع د. سارة أحمد. تحب أكّده؟"
                    )
                ),
            ]
        )
        runner = SimpleRunner(client=client)
        result = await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message=f"أبغى أحجز تنظيف أسنان يوم {day}",
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
        )
        self.assertEqual(client.calls, 3)
        names = [c["name"] for c in result.tool_calls_made]
        self.assertIn("propose_change", names)
        self.assertEqual(
            result.content,
            "تمام، معادك المقترح تنظيف الأسنان يوم "
            f"{day} الساعة 9:00 ص مع د. سارة أحمد. تحب أكّده؟",
        )
        # The second model call carried the nudge.
        nudge_call = client.seen_messages[1]
        self.assertTrue(
            any(
                "propose_change" in str(m.get("content") or "")
                for m in nudge_call
            )
        )

    async def test_direct_proposal_is_not_nudged(self):
        day = self._slot_day_name()
        client = _FakeClient(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="call-propose",
                            name="propose_change",
                            arguments=self._propose_args(),
                        )
                    ]
                ),
                ModelResponse(
                    content=(
                        "تمام، معادك المقترح تنظيف الأسنان يوم "
                        f"{day} الساعة 9:00 ص مع د. سارة أحمد. تحب أكّده؟"
                    )
                ),
            ]
        )
        runner = SimpleRunner(client=client)
        result = await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message=f"أبغى أحجز تنظيف أسنان يوم {day}",
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
        )
        self.assertEqual(client.calls, 2)
        names = [c["name"] for c in result.tool_calls_made]
        self.assertIn("propose_change", names)


class TestProposalPresented(unittest.TestCase):
    """The proposal-presentation check (live reschedule bug 2026-12-06).

    A propose_change that returned "proposed" must be presented by the
    reply (its time, or "مقترح" / "المعاد الجديد", or the appointment +
    service/doctor) and the reply must ask for confirmation.
    """

    def _reschedule_calls(self):
        return [
            {
                "name": "propose_change",
                "status": "ok",
                "result": {
                    "status": "proposed",
                    "proposal": {
                        "service_name": "تنظيف الأسنان",
                        "doctor_name": "د. سارة أحمد",
                        "status": "confirmed",
                        "starts_at": "2026-12-07T10:00:00+03:00",
                        "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                        "new_starts_at": "2026-12-07T11:00:00+03:00",
                        "new_label": "الاثنين 7 ديسمبر 2026، الساعة 11:00 ص",
                    },
                },
            }
        ]

    def test_live_draft_greeting_not_presented(self):
        # The exact live reply from trace a035e910.
        reply = (
            "جهزت لك مسودة الرد:\n\n"
            "«هلا والله أستاذ حامد 👋 أنا نور، من استقبال العيادة. "
            "كيف أقدر أساعدك اليوم؟»\n\n"
            "لو تحب أحط اسم العيادة في الجملة الثانية أو أضيف عبارة "
            "تأكيد الحجز، قلّي وأعدّلها لك."
        )
        self.assertIs(proposal_presented(reply, self._reschedule_calls()), False)

    def test_good_reply_presented(self):
        self.assertIs(
            proposal_presented(
                "المعاد الجديد المقترح الساعة 11 — تحب أكّده؟",
                self._reschedule_calls(),
            ),
            True,
        )

    def test_time_without_confirmation_ask_not_presented(self):
        self.assertIs(
            proposal_presented("المعاد الجديد الساعة 11.", self._reschedule_calls()),
            False,
        )

    def test_no_proposal_returns_none(self):
        self.assertIsNone(proposal_presented("هلا والله.", []))

    def test_slot_taken_returns_none(self):
        calls = [
            {
                "name": "propose_change",
                "status": "ok",
                "result": {"status": "slot_taken", "reason": "taken"},
            }
        ]
        self.assertIsNone(proposal_presented("الوقت ده محجوز.", calls))


class TestProposalPresentationNudge(unittest.IsolatedAsyncioTestCase):
    """The runner re-asks when a proposal was made but the draft ignores it.

    Live reschedule bug 2026-12-06: the model proposed 11:00 and then
    sent a draft greeting. The runner now fires one extra round with
    the proposal quoted (the in-round defence). Decision 9.6: the
    verifier no longer withholds a still-bad reply — the patient gets
    the reply (or the fixed safe message when another rule blocks it)
    and the miss is recorded offline (see the eval case
    reschedule-draft-reply-74).
    """

    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        # A confirmed 10:00 cleaning for the test patient, so the
        # scripted reschedule proposal resolves it.
        from app.modules.ai.agents.clinic.tools import appointments
        from app.modules.ai.agents.clinic.tools._shared import ToolContext
        from tests.helpers import next_weekday_at

        ctx = ToolContext(
            session=self.session,
            tenant_id=TENANT_ID,
            clinic=self.seed["clinic"],
            conversation_id=CONVERSATION_ID,
            patient_phone=PATIENT_PHONE,
            patient_name="مريض الاختبار",
        )
        await appointments._book_appointment(
            ctx,
            patient_name="مريض الاختبار",
            service_id=str(self.seed["cleaning"].id),
            starts_at=next_weekday_at(10, 0).isoformat(),
            doctor_id=str(self.seed["doctor"].id),
        )
        await self.session.commit()

    async def asyncTearDown(self):
        await self.session.close()

    def _monday_11am_iso(self):
        monday = _next_weekday(0)
        return datetime.combine(
            monday, time(11, 0), tzinfo=ZoneInfo("Asia/Riyadh")
        ).isoformat()

    def _reschedule_args(self):
        return {
            "kind": "reschedule",
            "starts_at": self._monday_11am_iso(),
            "patient_name": "مريض الاختبار",
        }

    async def _run(self, responses, user_message="غيّر المعاد للساعة 11"):
        client = _FakeClient(responses)
        runner = SimpleRunner(client=client)
        result = await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message=user_message,
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
        )
        return client, result

    async def test_draft_greeting_gets_nudged_into_presentation(self):
        draft_greeting = (
            "جهزت لك مسودة الرد:\n\n"
            "«هلا والله أستاذ حامد 👋 أنا نور، من استقبال العيادة. "
            "كيف أقدر أساعدك اليوم؟»\n\n"
            "لو تحب أحط اسم العيادة في الجملة الثانية أو أضيف عبارة "
            "تأكيد الحجز، قلّي وأعدّلها لك."
        )
        client, result = await self._run(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="call-propose",
                            name="propose_change",
                            arguments=self._reschedule_args(),
                        )
                    ]
                ),
                ModelResponse(content=draft_greeting),
                ModelResponse(
                    content="المعاد الجديد المقترح الساعة 11 — تحب أكّده؟"
                ),
            ]
        )
        self.assertEqual(client.calls, 3)
        self.assertEqual(
            result.content, "المعاد الجديد المقترح الساعة 11 — تحب أكّده؟"
        )
        # The third model call carried the nudge with the proposed label.
        nudge_call = client.seen_messages[2]
        self.assertTrue(
            any(
                "11:00" in str(m.get("content") or "")
                for m in nudge_call
                if m.get("role") == "user"
            )
        )

    async def test_direct_presentation_is_not_nudged(self):
        client, result = await self._run(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="call-propose",
                            name="propose_change",
                            arguments=self._reschedule_args(),
                        )
                    ]
                ),
                ModelResponse(
                    content="المعاد الجديد المقترح الساعة 11 — تحب أكّده؟"
                ),
            ]
        )
        self.assertEqual(client.calls, 2)
        self.assertEqual(
            result.content, "المعاد الجديد المقترح الساعة 11 — تحب أكّده؟"
        )

    async def test_nudge_fires_at_most_once(self):
        draft_greeting = "جهزت لك مسودة الرد: «هلا والله أستاذ حامد 👋 أنا نور، من استقبال العيادة.»"
        client, result = await self._run(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="call-propose",
                            name="propose_change",
                            arguments=self._reschedule_args(),
                        )
                    ]
                ),
                ModelResponse(content=draft_greeting),
                ModelResponse(content=draft_greeting),
            ]
        )
        self.assertEqual(client.calls, 3)
        # The runner returns the still-bad draft; the verifier withholds
        # it downstream (eval case reschedule-draft-reply-74).
        self.assertEqual(result.content, draft_greeting)


if __name__ == "__main__":
    unittest.main()
