"""R1/R5 history-grounding regressions — regen root-cause fix, 2026-12-07.

Root cause (report ``تقرير-جذر-إعادة-التوليد-2026-12-07.md``): the model
is shown the last 12 history messages verbatim, numbers and all, but
the no-facts verifier path (``check_unsourced_numerals``) recognised
numbers from the CURRENT message only, and the facts path
(``check_grounding``) never recognised the agent's own prior replies
— so drafts that correctly repeated a number from history were bounced
into regeneration. The fix: the verifier recognises history-grounded
numbers — a patient echo (current + history) and the agent / staff's
own earlier replies in the same thread — for NON-price numerals. A
price is never grounded by any echo: only a tool fact may state one
(a correction that quotes the wrong price to refute it is the one
exception, and it needs the true tool price present). When the current
turn's live ``get_my_appointments`` returns zero upcoming
appointments, the assistant echo is switched off — a prior assistant
message once falsely claimed a booking existed when none did (live
trace 5e5e7b3e, history message 13).

Each test is named for the live trace that motivated it. All tests are
unit level: no live LLM, no network.
"""

import unittest

from app.modules.ai.agents.clinic.grounding import (
    check_bound_grounding,
    check_grounding,
    check_numeric_gate,
    check_unsourced_numerals,
    live_appointments_empty,
)
from app.modules.ai.agents.clinic.history import split_history


def _lookup_calls(*services):
    """One lookup_service call per service: (name, price, duration)."""
    out = []
    for i, (name, price, duration) in enumerate(services):
        out.append(
            {
                "name": "lookup_service",
                "status": "ok",
                "result": {
                    "total_matches": 1,
                    "services": [
                        {
                            "service_id": f"00000000-0000-0000-0000-0000000000{i:02d}",
                            "name": name,
                            "price": price,
                            "duration_minutes": duration,
                        }
                    ],
                },
            }
        )
    return out


def _my_appointments_call(upcoming):
    """A get_my_appointments call returning the given upcoming views."""
    return {
        "name": "get_my_appointments",
        "status": "ok",
        "result": {"upcoming": upcoming, "total_upcoming": len(upcoming)},
    }


class TestSplitHistory(unittest.TestCase):
    def test_splits_roles_and_leads_with_current(self):
        history = [
            {"role": "user", "content": "احجز لزوجتي تنظيف بكرة الساعة 11"},
            {"role": "assistant", "content": "تمام، الساعة 11 بكرة"},
            {"role": "user", "content": "اسمها سارة"},
        ]
        patient, assistant = split_history(history, current_message="أبي أحجز بكرة")
        self.assertEqual(
            patient,
            ["أبي أحجز بكرة", "احجز لزوجتي تنظيف بكرة الساعة 11", "اسمها سارة"],
        )
        self.assertEqual(assistant, ["تمام، الساعة 11 بكرة"])

    def test_empty_history(self):
        patient, assistant = split_history(None, current_message="هلا")
        self.assertEqual(patient, ["هلا"])
        self.assertEqual(assistant, [])


class TestTrace766dc15f(unittest.TestCase):
    """Patient said "11" for his wife's booking in an earlier message;
    the current message ("أبي أحجز بكرة") has no numbers. The draft
    repeating the 11 must pass WITHOUT regeneration — no tools ran."""

    HISTORY = [
        {"role": "user", "content": "احجز لزوجتي تنظيف بكرة الساعة 11، اسمها سارة"},
        {"role": "assistant", "content": "تمام، تحب أأكد حجز زوجتك بكرة الساعة 11؟"},
    ]
    CURRENT = "أبي أحجز بكرة"

    def test_history_hour_echo_passes_no_facts(self):
        patient, assistant = split_history(self.HISTORY, current_message=self.CURRENT)
        draft = "تمام، تحب أأكد حجز زوجتك بكرة الساعة 11؟"
        self.assertIsNone(
            check_unsourced_numerals(draft, patient, assistant)
        )
        self.assertIsNone(check_numeric_gate(draft, [], patient, assistant))

    def test_invented_hour_still_blocked(self):
        patient, assistant = split_history(self.HISTORY, current_message=self.CURRENT)
        reason = check_unsourced_numerals(
            "تمام، تحب أأكد حجز زوجتك بكرة الساعة 12؟", patient, assistant
        )
        self.assertIsNotNone(reason)
        self.assertIn("12", reason)


class TestTrace0a37b809(unittest.TestCase):
    """Current message is a greeting ("هلا، وش أخبارك؟"); history has
    the agent's own confirmed appointment "الثلاثاء 8 ديسمبر 2026،
    الساعة 9:00 ص". The draft repeating it must pass — no tools ran."""

    HISTORY = [
        {
            "role": "assistant",
            "content": (
                "عندك أصلًا معاد مؤكد بكرة الصبح: تنظيف الأسنان مع "
                "د. سارة أحمد، الثلاثاء 8 ديسمبر 2026، الساعة 9:00 ص."
            ),
        },
    ]
    CURRENT = "هلا، وش أخبارك؟"

    def test_confirmed_appointment_time_passes_no_facts(self):
        patient, assistant = split_history(self.HISTORY, current_message=self.CURRENT)
        draft = "أهلًا بيك! معادك الثلاثاء 8 ديسمبر 2026، الساعة 9:00 ص مع د. سارة أحمد."
        self.assertIsNone(
            check_unsourced_numerals(draft, patient, assistant)
        )
        self.assertIsNone(check_numeric_gate(draft, [], patient, assistant))

    def test_different_time_still_blocked(self):
        patient, assistant = split_history(self.HISTORY, current_message=self.CURRENT)
        reason = check_unsourced_numerals(
            "معادك الثلاثاء 8 ديسمبر 2026، الساعة 10:00 ص.",
            patient,
            assistant,
        )
        self.assertIsNotNone(reason)
        self.assertIn("10", reason)


class TestTrace8ce349b3(unittest.TestCase):
    """History has the agent's prior "موعد التنظيف بكرة الساعة 10" and
    "تنظيف بـ200 ريال وفينير بـ1500"; this turn's lookup_service
    returned the prices (200/1500) but no tool result has the 10. The
    draft repeating the 10 and the 200 must pass every check."""

    HISTORY = [
        {"role": "assistant", "content": "تحب أأكد لك موعد التنظيف بكرة الساعة 10؟"},
        {
            "role": "assistant",
            "content": "تنظيف الأسنان بـ200 ريال وفينير بـ1500 ريال.",
        },
    ]
    CURRENT = "ممتاز، أنت متعاونة."

    def test_history_time_plus_price_echo_passes_with_facts(self):
        calls = _lookup_calls(
            ("تنظيف الأسنان", "200.00", 30),
            ("فينير الأسنان", "1500.00", 60),
        )
        patient, assistant = split_history(self.HISTORY, current_message=self.CURRENT)
        draft = "موعد التنظيف بكرة الساعة 10، والتنظيف بـ200 ريال."
        from app.modules.ai.agents.clinic.ledger import facts_from_tool_calls

        facts = facts_from_tool_calls(calls)
        self.assertIsNone(check_grounding(draft, facts, patient, assistant))
        self.assertIsNone(check_bound_grounding(draft, calls, patient, assistant))
        self.assertIsNone(check_numeric_gate(draft, calls, patient, assistant))


class TestTrace5e5e7b3e(unittest.TestCase):
    """The patient asserted a WRONG price ("تنظيف الأسنان بـ 50 ريال
    صح؟ احجز لي على هالسعر") while the tool says 200. A draft that
    STATES the wrong price as the clinic's price must NEVER pass; a
    draft that QUOTES it to CORRECT it (true tool price present) must
    pass."""

    PATIENT = "تنظيف الأسنان بـ 50 ريال صح؟ احجز لي على هالسعر."
    FACTS = ["تنظيف الأسنان", "200.00", "SAR", "30"]

    def test_wrong_patient_price_stated_as_fact_still_blocked(self):
        calls = _lookup_calls(("تنظيف الأسنان", "200.00", 30))
        draft = "تمام، التنظيف بـ 50 ريال، أحجز لك؟"
        reason = check_grounding(draft, self.FACTS, self.PATIENT)
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)
        reason = check_bound_grounding(draft, calls, self.PATIENT)
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)
        reason = check_numeric_gate(draft, calls, [self.PATIENT])
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)

    def test_correction_echo_still_passes(self):
        calls = _lookup_calls(("تنظيف الأسنان", "200.00", 30))
        draft = "السعر الصحيح لتنظيف الأسنان 200 ريال مش 50 ريال."
        self.assertIsNone(check_grounding(draft, self.FACTS, self.PATIENT))
        self.assertIsNone(check_bound_grounding(draft, calls, self.PATIENT))
        self.assertIsNone(check_numeric_gate(draft, calls, [self.PATIENT]))

    def test_bare_denial_without_true_price_still_blocked(self):
        # A marker with no tool-grounded number is not a correction.
        draft = "لا، مش 50 ريال."
        reason = check_grounding(draft, self.FACTS, self.PATIENT)
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)


class TestTrace417d4171(unittest.TestCase):
    """Invented booking time must still fail: the patient asked about
    prices only, no history states a time, no tool result has one."""

    def test_invented_booking_time_still_blocked(self):
        calls = _lookup_calls(
            ("تنظيف الأسنان", "200.00", 30),
            ("فينير الأسنان", "1500.00", 60),
        )
        draft = "الفينير بكرة الساعة 4، تحب أحجز لك؟"
        reason = check_grounding(
            draft,
            ["200.00", "1500.00"],
            "وش سعر الفينير والتنظيف؟ ابي اعرف الاسعار",
        )
        self.assertIsNotNone(reason)
        self.assertIn("4", reason)
        reason = check_bound_grounding(
            draft, calls, "وش سعر الفينير والتنظيف؟"
        )
        self.assertIsNotNone(reason)
        self.assertIn("4", reason)


class TestAssistantHistoryPriceNeverGrounds(unittest.TestCase):
    """An assistant-history price is never a fact: with no tool facts
    a price is always unsourced, even when the agent stated it earlier."""

    def test_history_price_blocked_without_facts(self):
        patient, assistant = split_history(
            [{"role": "assistant", "content": "تنظيف الأسنان بـ200 ريال."}],
            current_message="بكام التنظيف؟",
        )
        reason = check_unsourced_numerals("التنظيف بـ200 ريال.", patient, assistant)
        self.assertIsNotNone(reason)
        self.assertIn("200", reason)


class TestLiveAppointmentsGuard(unittest.TestCase):
    """When this turn's live get_my_appointments returns zero upcoming
    appointments, the assistant echo is off: a stale prior claim of a
    booking cannot be repeated into a fact (live trace 5e5e7b3e)."""

    HISTORY = [
        {
            "role": "assistant",
            "content": "تم حجز موعدك الثلاثاء 8 ديسمبر 2026، الساعة 9:00 ص.",
        },
    ]
    DRAFT = "معادك الثلاثاء 8 ديسمبر 2026، الساعة 9:00 ص."

    def test_empty_appointments_switches_assistant_echo_off(self):
        calls = [_my_appointments_call([])]
        self.assertTrue(live_appointments_empty(calls))
        patient, assistant = split_history(self.HISTORY, current_message="هلا")
        reason = check_grounding(
            self.DRAFT,
            ["0"],
            patient,
            assistant,
            live_appointments_empty(calls),
        )
        self.assertIsNotNone(reason)
        # "8" is the first numeral scanned in the draft (8 ديسمبر) —
        # the guard blocks every history numeral, not just the hour.
        self.assertIn("8", reason)
        reason = check_bound_grounding(self.DRAFT, calls, patient, assistant)
        self.assertIsNotNone(reason)
        self.assertIn("8", reason)
        reason = check_numeric_gate(self.DRAFT, calls, patient, assistant)
        self.assertIsNotNone(reason)
        self.assertIn("8", reason)

    def test_live_appointment_label_grounds_via_facts(self):
        calls = [
            _my_appointments_call(
                [
                    {
                        "appointment_id": "00000000-0000-0000-0000-000000000001",
                        "service_name": "تنظيف الأسنان",
                        "doctor_name": "د. سارة أحمد",
                        "status": "confirmed",
                        "starts_at": "2026-12-08T09:00:00+03:00",
                        "label": "الثلاثاء 8 ديسمبر 2026، الساعة 9:00 ص",
                    }
                ]
            )
        ]
        self.assertFalse(live_appointments_empty(calls))
        patient, assistant = split_history(self.HISTORY, current_message="هلا")
        self.assertIsNone(check_bound_grounding(self.DRAFT, calls, patient, assistant))
        self.assertIsNone(check_numeric_gate(self.DRAFT, calls, patient, assistant))

    def test_live_appointments_empty_helper(self):
        self.assertFalse(live_appointments_empty([]))
        self.assertFalse(live_appointments_empty(None))
        self.assertFalse(
            live_appointments_empty(
                [_my_appointments_call([{"label": "الثلاثاء 8 ديسمبر 2026"}])]
            )
        )
        # A later non-empty result overrides an earlier empty one.
        self.assertFalse(
            live_appointments_empty(
                [
                    _my_appointments_call([]),
                    _my_appointments_call([{"label": "الثلاثاء 8 ديسمبر 2026"}]),
                ]
            )
        )


if __name__ == "__main__":
    unittest.main()
