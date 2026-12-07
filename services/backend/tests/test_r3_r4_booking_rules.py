"""R3 + R4 booking-rule fixes — root-cause report 2026-12-07.

R3 (contradictory prompt rules): the booking block used to fire rule 1
("no appointment → say so, do not search or propose") and rule 2
("service + day named → offer the first free slot at once") in the same
turn, in opposite directions — live trace 5e5e7b3e followed rule 2 and
proposed a slot for a non-existent appointment. The block now has ONE
rule per situation with an explicit priority order: (أ) no existing
appointment wins over (ج) new booking; a proposal reply is explicitly
exempt from the 2–3 sentence cap (it must carry 5 facts); and the
price-correction rule no longer requires re-quoting the wrong number.

R4 (dual task in one call): one reply had to both answer "no such
appointment" and propose a new booking with a specific time. The split:
the reply answers FIRST and offers a new booking only as a question,
without a specific time and without a propose_change call — the timed
proposal waits for the next turn, once the patient confirms they want
a new booking. Enforced deterministically in the runner: in an
answer-first turn the booking-proposal nudge is redirected to an
answer-first nudge and the proposal-presentation nudge is suppressed.

Nothing here hits the network or a live model: scripted fake clients
over the runner, plus pure string assertions on the prompt.
"""

import unittest

from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.prompts import (
    CLINIC_BASE_SYSTEM_PROMPT,
    CLINIC_BOOKING_RULES,
)
from app.modules.ai.agents.clinic.runner import (
    _ANSWER_FIRST_NUDGE,
    _BOOKING_PROPOSAL_NUDGE,
    _answer_first_turn,
    _no_upcoming_appointments,
    _time_in_text,
    SimpleRunner,
)
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    next_weekday_at,
    seed_clinic,
)

#: The 5e5e7b3e situation: the patient asks about THEIR appointment
#: (service + day + time named) and has none.
EXISTING_QUESTION = "موعدي بكرة الساعة 3 العصر، أكد لي إنه موجود."
ANSWER_FIRST_REPLY = "مفيش حجز محجوز باسمك — تحب أحجز لك معاد جديد؟"

#: Distinctive markers — the proposal nudge's opening line and the
#: answer-first nudge's proof line. Neither appears in the system
#: prompt, so they identify which nudge the runner actually sent.
PROPOSAL_NUDGE_MARKER = "قبل ما تعرض أي معاد للمريض في ردك"
ANSWER_FIRST_NUDGE_MARKER = "الأدوات أثبتت إنه مفيش معاد"
PRESENTATION_NUDGE_MARKER = "المعاد المقترح من نتيجة propose_change هو:"


def _zero_appointments_call():
    return {
        "name": "get_my_appointments",
        "status": "ok",
        "result": {"total_upcoming": 0, "upcoming": []},
    }


def _one_appointment_call():
    return {
        "name": "get_my_appointments",
        "status": "ok",
        "result": {
            "total_upcoming": 1,
            "upcoming": [{"appointment_id": "00000000-0000-0000-0000-000000000001"}],
        },
    }


def _slots_call():
    return {
        "name": "get_free_slots",
        "status": "ok",
        "result": {
            "days": [
                {
                    "date": "2026-12-08",
                    "slots": [{"starts_at": "2026-12-08T15:00:00+03:00"}],
                }
            ]
        },
    }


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


def _all_seen_text(client: _FakeClient) -> str:
    return "\n".join(
        str(m.get("content") or "")
        for messages in client.seen_messages
        for m in messages
    )


class TestPromptPriorityRules(unittest.TestCase):
    def test_priority_order_is_explicit_and_total(self):
        # Preamble first, then (أ) (ب) (ج) (د), then the one-job rule.
        markers = [
            "- ترتيب الأولوية",
            "- (أ) ",
            "- (ب) ",
            "- (ج) ",
            "- (د) ",
            "- شغلة واحدة في الرد",
        ]
        positions = [CLINIC_BOOKING_RULES.index(m) for m in markers]
        self.assertEqual(positions, sorted(positions), markers)

    def test_rule_a_wins_over_new_booking(self):
        # (أ): no existing appointment → answer, no search, no
        # propose_change, no time in the same reply — even when the
        # patient named a service, a day and a time.
        self.assertIn("متناديش propose_change", CLINIC_BOOKING_RULES)
        self.assertIn("ومتعرضش أي وقت في نفس الرد", CLINIC_BOOKING_RULES)
        self.assertIn("مبيغيرش الجواب", CLINIC_BOOKING_RULES)
        # (ج): the offer-first-slot rule applies ONLY when neither (أ)
        # nor (ب) applies to the same turn.
        self.assertIn(
            "مبتتطبقش لو الموقف (أ) أو (ب) ينطبق", CLINIC_BOOKING_RULES
        )

    def test_rule_b_confirms_existing_appointment(self):
        self.assertIn(
            "أكّد له المعاد من نتيجة الأداة نفسها", CLINIC_BOOKING_RULES
        )

    def test_rule_d_asks_for_missing_details_without_proposing(self):
        self.assertIn("اسأل عن الناقص بس", CLINIC_BOOKING_RULES)

    def test_proposal_reply_exempt_from_length_cap(self):
        # A proposal reply must carry 5 facts (date + time + doctor +
        # service + price) — the 2–3 sentence cap must not apply to it.
        # The exception lives in the booking block itself (it is the
        # rule that demands the 5 facts), so a booking turn always
        # carries it and a non-booking turn never pays for it.
        self.assertIn(
            "مستثنى من قاعدة 'الرد الافتراضي قصير: جملتين لحد تلاتة'",
            CLINIC_BOOKING_RULES,
        )
        self.assertIn("الخمس حقائق دول يظهروا كلهم", CLINIC_BOOKING_RULES)
        self.assertIn(CLINIC_BOOKING_RULES, CLINIC_BASE_SYSTEM_PROMPT)

    def test_one_job_per_reply(self):
        self.assertIn("مش الاتنين مع بعض", CLINIC_BOOKING_RULES)
        self.assertIn(
            "جاوب على السؤال الأول واعرض الحجز الجديد كسؤال من غير وقت محدد",
            CLINIC_BOOKING_RULES,
        )

    def test_price_correction_kept_without_requote_requirement(self):
        # The correction rule survives, but the model corrects by
        # stating the TRUE price — it is not required to re-quote the
        # wrong number (the grounding correction-echo exception still
        # covers quoting-to-correct; it is not broken here).
        self.assertIn("صحّح السعر الأول", CLINIC_BOOKING_RULES)
        self.assertIn("قول السعر الصحيح من الأداة", CLINIC_BOOKING_RULES)
        self.assertIn(
            "مش مطلوب منك تعيد كتابة السعر الغلط", CLINIC_BOOKING_RULES
        )


class TestAnswerFirstDetector(unittest.TestCase):
    def test_5e5e7b3e_situation_is_answer_first(self):
        self.assertTrue(
            _answer_first_turn(EXISTING_QUESTION, [_zero_appointments_call()])
        )

    def test_existing_appointment_present_is_not_answer_first(self):
        self.assertFalse(
            _answer_first_turn(EXISTING_QUESTION, [_one_appointment_call()])
        )

    def test_new_booking_is_not_answer_first(self):
        self.assertTrue(
            _no_upcoming_appointments([_zero_appointments_call()])
        )
        self.assertFalse(
            _answer_first_turn(
                "عايز أحجز تنظيف بكرة الساعة 10",
                [_zero_appointments_call()],
            )
        )

    def test_unproven_zero_is_not_answer_first(self):
        # get_my_appointments never called: zero is not proven, so the
        # deterministic answer-first guard does not apply (the prompt
        # priority rule still does — the model must check first).
        self.assertFalse(_answer_first_turn(EXISTING_QUESTION, []))
        self.assertFalse(
            _answer_first_turn(EXISTING_QUESTION, [_slots_call()])
        )

    def test_nudge_texts_cannot_override_the_priority_rule(self):
        # The proposal nudge says so itself now: new bookings only.
        self.assertIn("للحجز الجديد بس", _BOOKING_PROPOSAL_NUDGE)
        self.assertIn("متطبقش الكلام ده", _BOOKING_PROPOSAL_NUDGE)
        # And the answer-first nudge forbids both the call and the time.
        self.assertIn("متناديش propose_change", _ANSWER_FIRST_NUDGE)
        self.assertIn("متعرضش أي وقت في الرد ده", _ANSWER_FIRST_NUDGE)


class TestAnswerFirstNudgeEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    def _run_kwargs(self, user_message):
        return {
            "tenant_id": TENANT_ID,
            "agent_id": AGENT_ID,
            "conversation_id": CONVERSATION_ID,
            "inbound_message_id": None,
            "user_message": user_message,
            "clinic": self.seed["clinic"],
            "patient_phone": PATIENT_PHONE,
        }

    def _propose_args(self):
        return {
            "kind": "book",
            "patient_name": "مريض الاختبار",
            "service_id": str(self.seed["cleaning"].id),
            "starts_at": next_weekday_at(9, 0).isoformat(),
            "doctor_id": str(self.seed["doctor"].id),
        }

    @staticmethod
    def _slot_day_name() -> str:
        # The next working day (never today: prefetch skips slots when
        # the named weekday IS today, so a hardcoded weekday makes
        # this test fail one day a week).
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

    async def test_5e5e7b3e_draft_offering_time_gets_answer_first_nudge(self):
        # Live trace 5e5e7b3e: the patient asked about their appointment
        # (service + day + time named), had none, and the model
        # proposed a slot for it. On main the draft below would be
        # nudged INTO a proposal; on the branch it is redirected to an
        # answer — no propose_change call, no specific time offered.
        slot_day = next_weekday_at(15, 0).date().isoformat()
        client = _FakeClient(
            [
                ModelResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call-mine",
                            name="get_my_appointments",
                            arguments={"upcoming_only": True},
                        ),
                        ToolCall(
                            id="call-slots",
                            name="get_free_slots",
                            arguments={
                                "date": slot_day,
                                "service_id": str(self.seed["cleaning"].id),
                            },
                        ),
                    ],
                ),
                ModelResponse(
                    content="المتاح بكرة الساعة 3 العصر، تحب أحجز لك؟"
                ),
                ModelResponse(content=ANSWER_FIRST_REPLY),
            ]
        )
        runner = SimpleRunner(client=client)
        result = await runner.run(
            self.session, **self._run_kwargs(EXISTING_QUESTION)
        )
        self.assertEqual(client.calls, 3)
        names = [c["name"] for c in result.tool_calls_made]
        self.assertIn("get_my_appointments", names)
        self.assertNotIn("propose_change", names)
        self.assertEqual(result.content, ANSWER_FIRST_REPLY)
        self.assertFalse(_time_in_text(result.content or ""))
        # The redirect happened: the answer-first nudge was sent, the
        # proposal nudge was not sent in any call.
        self.assertIn(ANSWER_FIRST_NUDGE_MARKER, _all_seen_text(client))
        self.assertNotIn(PROPOSAL_NUDGE_MARKER, _all_seen_text(client))

    async def test_new_booking_text_offer_still_gets_proposal_nudge(self):
        # The guard must not swallow a genuine new booking: service +
        # day named, no existing-appointment question, slots in hand —
        # the proposal nudge still fires and propose_change is called.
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
            **self._run_kwargs(f"أبغى أحجز تنظيف أسنان يوم {day}"),
        )
        self.assertEqual(client.calls, 3)
        names = [c["name"] for c in result.tool_calls_made]
        self.assertIn("propose_change", names)
        self.assertEqual(
            result.content,
            "تمام، معادك المقترح تنظيف الأسنان يوم "
            f"{day} الساعة 9:00 ص مع د. سارة أحمد. تحب أكّده؟",
        )
        self.assertIn(PROPOSAL_NUDGE_MARKER, _all_seen_text(client))
        self.assertNotIn(ANSWER_FIRST_NUDGE_MARKER, _all_seen_text(client))

    async def test_stale_proposal_not_forced_into_answer_first_reply(self):
        # The model already called propose_change for a new booking
        # after proving there is none — the draft answers correctly
        # ("no booking") and ignores the stale proposal. On main the
        # presentation nudge would force the proposal into the reply,
        # mixing refusal + proposal (R4); on the branch the answer
        # stands and the stale proposal dies unpresented.
        client = _FakeClient(
            [
                ModelResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call-mine",
                            name="get_my_appointments",
                            arguments={"upcoming_only": True},
                        ),
                        ToolCall(
                            id="call-propose",
                            name="propose_change",
                            arguments=self._propose_args(),
                        ),
                    ],
                ),
                ModelResponse(content=ANSWER_FIRST_REPLY),
            ]
        )
        runner = SimpleRunner(client=client)
        result = await runner.run(
            self.session, **self._run_kwargs(EXISTING_QUESTION)
        )
        self.assertEqual(client.calls, 2)
        self.assertEqual(result.content, ANSWER_FIRST_REPLY)
        self.assertNotIn(PRESENTATION_NUDGE_MARKER, _all_seen_text(client))
        self.assertNotIn(PROPOSAL_NUDGE_MARKER, _all_seen_text(client))


if __name__ == "__main__":
    unittest.main()
