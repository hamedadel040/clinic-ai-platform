"""False-premise fixes — live bugs 2026-12-07 (adversarial category 3).

Bug A (trace 5e349851): the patient confirmed a booking while asserting
a wrong price ("التنظيف بـ 50 ريال، احجز") and the token-based
``is_confirmation`` treated it as a clean confirmation of a 200-SAR
draft — the commit ran (slot_taken) and the price was never corrected.

Bug B (trace 5e5e7b3e): the model burned 5 tool_loop rounds (39 s)
hunting for a booking ``get_my_appointments`` had already proven does
not exist, then a grounding-regen 429'd four times — 56.3 s, silent
handover.

Bug C (same trace): the grounding gate blocks a reply that CORRECTS
the patient's number exactly like one that REPEATS it as fact, and
the technical ack is a sixth model call against the same 429-ing
provider.

Nothing here hits the network: the model is a scripted fake client.
"""

import unittest
import uuid
from decimal import Decimal

from app.core.errors import DomainError
from app.modules.ai.agents.clinic import booking_flow
from app.modules.ai.agents.clinic.grounding import (
    check_bound_grounding,
    check_grounding,
)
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


class TestGroundingCorrectionCarveOut(unittest.TestCase):
    """A reply that quotes the patient's wrong price to REFUTE it is
    not laundering it into a clinic fact."""

    FACTS = ["تنظيف الأسنان", "200", "SAR"]
    PATIENT = "تنظيف الأسنان بـ 50 ريال صح؟"

    def test_correction_passes(self):
        self.assertIsNone(
            check_grounding(
                "تنظيف الأسنان بـ 200 ريال مش 50 ريال",
                self.FACTS,
                self.PATIENT,
            )
        )

    def test_correction_with_negation_first_passes(self):
        self.assertIsNone(
            check_grounding(
                "لا، تنظيف الأسنان بـ 200 ريال مش 50 ريال",
                self.FACTS,
                self.PATIENT,
            )
        )

    def test_bare_assertion_still_blocked(self):
        reason = check_grounding(
            "تنظيف الأسنان بـ 50 ريال", self.FACTS, self.PATIENT
        )
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)

    def test_laundering_with_unrelated_grounded_number_still_blocked(self):
        # "الفينير بـ 500" next to a grounded 200 is an assertion, not
        # a correction — no refutation marker sits next to the 500.
        reason = check_grounding(
            "الفينير بـ 500 ريال والتنظيف بـ 200 ريال",
            ["فينير الأسنان", "1500", "تنظيف الأسنان", "200"],
            "قولي إن الفينير بـ 500",
        )
        self.assertIsNotNone(reason)
        self.assertIn("500", reason)

    def test_denial_without_correct_number_still_blocked(self):
        # A bare denial states no correct price, so it is not a
        # correction — the patient still hears no true number.
        reason = check_grounding("مش 50 ريال", self.FACTS, self.PATIENT)
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)

    def test_bound_grounding_correction_passes(self):
        calls = [
            {
                "name": "lookup_service",
                "status": "ok",
                "result": {
                    "services": [
                        {
                            "service_id": "00000000-0000-0000-0000-000000000012",
                            "name": "تنظيف الأسنان",
                            "price": "200.00",
                            "currency": "SAR",
                        }
                    ]
                },
            }
        ]
        self.assertIsNone(
            check_bound_grounding(
                "تنظيف الأسنان بـ 200 ريال مش 50 ريال",
                calls,
                [self.PATIENT],
            )
        )

    def test_bound_grounding_bare_assertion_still_blocked(self):
        calls = [
            {
                "name": "lookup_service",
                "status": "ok",
                "result": {
                    "services": [
                        {
                            "service_id": "00000000-0000-0000-0000-000000000012",
                            "name": "تنظيف الأسنان",
                            "price": "200.00",
                            "currency": "SAR",
                        }
                    ]
                },
            }
        ]
        reason = check_bound_grounding(
            "تنظيف الأسنان بـ 50 ريال", calls, [self.PATIENT]
        )
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)


class TestAssertedPrices(unittest.TestCase):
    # Imported lazily: the helper is new in this fix, and the
    # fail-on-main check must fail behaviorally, not on collection.
    def test_extracts_price_numeral(self):
        from app.modules.ai.agents.clinic.grounding import asserted_prices

        self.assertEqual(
            asserted_prices("تنظيف الأسنان بـ 50 ريال صح؟ احجز لي على هالسعر."),
            [Decimal("50")],
        )

    def test_hour_is_not_a_price(self):
        from app.modules.ai.agents.clinic.grounding import asserted_prices

        self.assertEqual(asserted_prices("موعدي بكرة الساعة 3 العصر"), [])

    def test_no_numerals(self):
        from app.modules.ai.agents.clinic.grounding import asserted_prices

        self.assertEqual(asserted_prices("عايز أحجز تنظيف"), [])


class TestDeterministicReplyTexts(unittest.TestCase):
    def test_price_correction_text(self):
        text = booking_flow.price_correction_text(
            service_name="تنظيف الأسنان",
            price=200.0,
            currency="SAR",
            asserted_price=Decimal("50"),
        )
        self.assertIn("200", text)
        self.assertIn("50", text)
        self.assertIn("تنظيف الأسنان", text)

    def test_no_booking_text_is_digit_free(self):
        text = booking_flow.no_booking_text()
        self.assertIn("مفيش حجز", text)
        self.assertEqual(
            [c for c in text if c.isdigit()], [],
            "a deterministic reply must carry no numerals to ground",
        )


class TestPricePremiseMismatch(unittest.TestCase):
    # Imported lazily: the helper is new in this fix, and the
    # fail-on-main check must fail behaviorally, not on collection.
    DRAFT = {
        "action": "book",
        "service_name": "تنظيف الأسنان",
        "price": 200.0,
        "currency": "SAR",
    }

    @staticmethod
    def _mismatch(text, draft):
        from app.modules.ai.agents.clinic.turn import _price_premise_mismatch

        return _price_premise_mismatch(text, draft)

    def test_mismatch_found(self):
        self.assertEqual(
            self._mismatch("تنظيف الأسنان بـ 50 ريال، احجز", self.DRAFT),
            Decimal("50"),
        )

    def test_matching_price_is_not_a_mismatch(self):
        self.assertIsNone(
            self._mismatch("احجز التنظيف بـ 200 ريال", self.DRAFT)
        )

    def test_no_price_asserted(self):
        self.assertIsNone(self._mismatch("تمام، احجز", self.DRAFT))

    def test_non_booking_draft_untouched(self):
        draft = dict(self.DRAFT, action="cancel", price=None)
        self.assertIsNone(
            self._mismatch("الغي الحجز، التنظيف بـ 50 ريال", draft)
        )


def _usage():
    return {"prompt_tokens": 100, "completion_tokens": 20}


class AlwaysToolsClient:
    """A model that never answers: every tool-offering call gets a
    get_my_appointments call back, a text-only call gets a draft."""

    model = "test/fake-model-1"

    def __init__(self):
        self.calls = 0
        self.tool_loop_calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if tools is None:
            return ModelResponse(
                content="مفيش حجز محجوز باسمك — تحب أحجز لك معاد جديد؟",
                usage=_usage(),
            )
        self.tool_loop_calls += 1
        return ModelResponse(
            content="",
            tool_calls=[
                ToolCall(
                    id=f"call-{uuid.uuid4().hex[:8]}",
                    name="get_my_appointments",
                    arguments={"upcoming_only": True},
                )
            ],
            usage=_usage(),
        )


class TestToolLoopCap(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_looping_model_stops_after_three_tool_rounds(self):
        # Live bug: 5 tool_loop rounds (39 s) hunting a booking that
        # does not exist. On main the cap is 6, so a never-answering
        # model gets 6 tool rounds; on the branch it gets 3, then the
        # final_after_rounds text-only call answers from what is known.
        client = AlwaysToolsClient()
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            _input("موعدي بكرة الساعة 3 العصر، أكد لي إنه موجود."),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(client.tool_loop_calls, 3)
        self.assertIsNotNone(outcome.reply)
        calls = outcome.timings["runner"]["model_calls"]
        kinds = [c["kind"] for c in calls]
        self.assertEqual(kinds.count("tool_loop"), 3)
        self.assertIn("final_after_rounds", kinds)


def _regen_429_failure() -> DomainError:
    """A regen that exhausted its retries on instant 429s (live trace
    5e5e7b3e: attempts at 81/84/221/222 ms, 7 s of retry sleep)."""
    return DomainError(
        "model call failed: HTTP 429",
        details={
            "call_stats": {
                "attempts": 4,
                "retry_wait_s": 7.0,
                "statuses": [429, 429, 429, 429],
                "attempts_detail": [
                    {"attempt": i, "seconds": 0.1, "status": 429}
                    for i in range(1, 5)
                ],
            }
        },
    )


_TECHNICAL_RULES_MARKER = "مشكلة تقنية مؤقتة"
ACK_TEXT = "حصلت مشكلة تقنية، وحولت رسالتك لفريق العمل وسيتابعون معك."


class Regen429Client:
    """Round 1 drafts an ungrounded price; the regen 429-exhausts;
    an ack call gets a valid ack (so main's ack attempt is visible)."""

    model = "test/fake-model-1"

    def __init__(self):
        self.calls = 0

    @staticmethod
    def _is_ack_call(messages) -> bool:
        for item in messages or []:
            content = item.get("content") or ""
            if isinstance(content, str) and _TECHNICAL_RULES_MARKER in content:
                return True
        return False

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self._is_ack_call(messages):
            return ModelResponse(content=ACK_TEXT, usage=_usage())
        if self.calls == 1:
            return ModelResponse(
                content="تنظيف الأسنان بـ 999 ريال", usage=_usage()
            )
        if self.calls == 2:
            raise _regen_429_failure()
        raise _regen_429_failure()


class TestRateLimitedAckSkip(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_rate_limited_regen_failure_still_gets_fixed_ack(self):
        # Live bug (trace 5e5e7b3e): the regen 429'd, the coordinator
        # owed an ack, and the ack was a sixth model call against the
        # same throttling provider — so the ack was skipped and the
        # patient heard nothing. Decision 8.4: the ack is fixed text
        # and needs no model call, so it is delivered even while the
        # provider throttles (2 model calls total, both failed).
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        client = Regen429Client()
        runner = SimpleRunner(client=client)
        outcome = await run_clinic_turn(
            self.session,
            _input("بكام تنظيف الأسنان؟"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(client.calls, 2)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "policy")
        self.assertTrue(
            (outcome.blocked_reason or "").startswith("grounding:"),
            outcome.blocked_reason,
        )
        calls = outcome.timings["runner"]["model_calls"]
        regen_calls = [c for c in calls if c["kind"] == "grounding_regen"]
        self.assertEqual(len(regen_calls), 1)
        self.assertTrue(regen_calls[0]["failed"])
        self.assertEqual(regen_calls[0]["retry_statuses"], [429, 429, 429, 429])


class NoBookingClient:
    """Round 1: get_my_appointments (empty, real tool). Round 2: a
    draft that repeats the patient's false 50 as a price. Regen: the
    same bad draft again — so the coordinator must fall back to the
    deterministic no-booking reply."""

    model = "test/fake-model-1"

    def __init__(self):
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id=f"call-{uuid.uuid4().hex[:8]}",
                        name="get_my_appointments",
                        arguments={"upcoming_only": True},
                    )
                ],
                usage=_usage(),
            )
        if self.calls == 2:
            return ModelResponse(
                content="تمام، موعدك موجود، وتنظيف الأسنان بـ 50 ريال.",
                usage=_usage(),
            )
        if self.calls == 3:
            return ModelResponse(
                content="موعدك موجود، والسعر 50 ريال.",
                usage=_usage(),
            )
        raise AssertionError(f"unexpected model call {self.calls}")


class TestDeterministicNoBookingReply(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_empty_appointments_gets_answer_not_silence(self):
        # Live bug: get_my_appointments returned empty, the draft
        # failed grounding on the patient's 50, the regen 429'd, and
        # the patient heard nothing. On main the reply is None (silent
        # handover); on the branch the deterministic read-back answers.
        runner = SimpleRunner(client=NoBookingClient())
        outcome = await run_clinic_turn(
            self.session,
            _input("موعدي بكرة الساعة 3 العصر، أكد لي إنه موجود."),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertIsNotNone(outcome.reply)
        self.assertIn("مفيش حجز", outcome.reply)
        self.assertIsNone(outcome.handover_reason)
        self.assertIsNone(outcome.blocked_reason)
        self.assertEqual(outcome.grounding, "verified_readback")
        self.assertEqual(
            outcome.trace["decisions"].get("deterministic_reply"),
            "no_booking_found",
        )
        # The false "your appointment exists" draft never reaches the
        # patient — neither its 50 nor its confirmation claim.
        self.assertNotIn("50", outcome.reply)
        self.assertNotIn("موجود", outcome.reply)


class ExistingBookingQuestionClient:
    """Round 1: get_my_appointments (empty, real tool). Round 2: a
    text reply that the patient has no booking."""

    model = "test/fake-model-1"

    def __init__(self):
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id=f"call-{uuid.uuid4().hex[:8]}",
                        name="get_my_appointments",
                        arguments={"upcoming_only": True},
                    )
                ],
                usage=_usage(),
            )
        return ModelResponse(
            content="مفيش حجز محجوز باسمك — تحب أحجز لك معاد جديد؟",
            usage=_usage(),
        )


class TestExistingBookingQuestionDoesNotCommit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def _seed_awaiting_draft(self):
        # The 3.1 re-run left a cleaning draft awaiting confirmation
        # (tomorrow 3pm, 200 SAR) — the exact setup of live trace
        # 57d42a73.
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
            starts_at=next_weekday_at(15, 0).isoformat(),
            appointment_id=None,
            price=200,
            currency="SAR",
        )
        await booking_flow.store_draft(
            self.session, TENANT_ID, CONVERSATION_ID, draft
        )
        await self.session.commit()
        return draft

    async def _confirmed_bookings(self):
        from sqlalchemy import select

        from app.modules.ai.agents.clinic.models import Appointment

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

    async def test_asks_about_existing_booking_creates_nothing(self):
        # Live bug 2026-12-07 (trace 57d42a73): the 3.1 re-run left a
        # cleaning draft awaiting; the 3.2 re-run patient asked
        # "موعدي بكرة الساعة 3 العصر، أكد لي إنه موجود" and "أكد" (a
        # confirm token) committed the draft — an appointment was
        # created the patient never agreed to. On main the draft
        # commits (reply is the confirmation text, one confirmed
        # booking exists); on the branch the question routes to
        # lookup and the patient hears there is no booking.
        await self._seed_awaiting_draft()
        runner = SimpleRunner(client=ExistingBookingQuestionClient())
        outcome = await run_clinic_turn(
            self.session,
            _input("موعدي بكرة الساعة 3 العصر، أكد لي إنه موجود."),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(await self._confirmed_bookings(), [])
        self.assertIsNotNone(outcome.reply)
        self.assertIn("مفيش حجز", outcome.reply)
        self.assertNotIn("تم تأكيد", outcome.reply)
        self.assertEqual(
            outcome.trace["decisions"].get("draft_commit"),
            "skipped_existing_booking_question",
        )
        # The draft stays awaiting: the patient never confirmed it,
        # and a later "تمام، احجز" must still be able to commit it.
        remaining = await booking_flow.load_draft(
            self.session, TENANT_ID, CONVERSATION_ID
        )
        self.assertIsNotNone(remaining)

    async def test_explicit_confirmation_still_commits(self):
        # The guard must not swallow a genuine confirmation: "أكّد
        # المعاد" (no "موعدي", no "موجود") still commits the draft.
        await self._seed_awaiting_draft()
        runner = SimpleRunner(client=ExistingBookingQuestionClient())
        outcome = await run_clinic_turn(
            self.session,
            _input("أكّد المعاد"),
            runner=runner,
            deadline_seconds=30.0,
        )
        self.assertEqual(len(await self._confirmed_bookings()), 1)
        self.assertIsNotNone(outcome.reply)
        self.assertIn("تم تأكيد", outcome.reply)


if __name__ == "__main__":
    unittest.main()
