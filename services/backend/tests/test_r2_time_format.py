"""R2 — dual time format in tool results (2026-12-07).

Every appointment reached the model twice: ISO 24h ``starts_at``
("2026-12-08T15:00:00+03:00") beside the Arabic 12h ``label``
("الثلاثاء 8 ديسمبر 2026، الساعة 3:00 م"). The ledger excluded the
ISO string, so the ``3`` in the label grounded but the ``15`` in the
ISO did not — a model quoting ``15:00`` failed grounding with
``ungrounded numeral: 15``.

Design (b): the ISO stays — the model must echo it back into booking
args (``parse_starts_at`` is ISO-only, so stripping it would break
booking) — and the ledger now derives its 24h ``"HH:MM"`` time-of-day
fact by structured parsing. Prices get the same treatment at the
model-visible layer: ``price`` + ``currency`` stay machine-readable,
and the serialized result carries one joined ``price_display``
("200 ريال" / "200 SAR").
"""

import json
import unittest

from app.modules.ai.agents.clinic.grounding import (
    check_bound_grounding,
    check_grounding,
)
from app.modules.ai.agents.clinic.ledger import (
    facts_from_tool_calls,
    grouped_facts_from_tool_calls,
)
from app.modules.ai.agents.clinic.runner import _tool_result_text


def _slots_call(starts_at="2026-12-08T15:00:00+03:00", label="الثلاثاء 8 ديسمبر 2026، الساعة 3:00 م"):
    """A get_free_slots result for Tuesday 8 Dec 2026, 3:00 PM."""
    return {
        "name": "get_free_slots",
        "status": "ok",
        "result": {
            "days": [
                {
                    "date": "2026-12-08",
                    "label": "الثلاثاء 8 ديسمبر 2026",
                    "slots": [
                        {
                            "starts_at": starts_at,
                            "label": label,
                            "doctor_id": "123e4567-e89b-12d3-a456-426614174000",
                            "doctor_name": "د. سارة أحمد",
                            "status": "متاح",
                        }
                    ],
                }
            ],
            "service_name": "تنظيف الأسنان",
        },
    }


def _proposal_call():
    """A propose_booking result (propose_change) for the same slot."""
    return {
        "name": "propose_booking",
        "status": "ok",
        "result": {
            "status": "proposed",
            "proposal": {
                "service_name": "تنظيف الأسنان",
                "doctor_name": "د. سارة أحمد",
                "label": "الثلاثاء 8 ديسمبر 2026، الساعة 3:00 م",
                "starts_at": "2026-12-08T15:00:00+03:00",
                "price": "200.00",
                "currency": "SAR",
            },
            "note": "اعرض المعاد ده على المريض واسأله يأكد — الحجز لسه متعملش.",
        },
    }


def _lookup_call():
    """A lookup_service result: price split as decimal + currency."""
    return {
        "name": "lookup_service",
        "status": "ok",
        "result": {
            "service_id": "123e4567-e89b-12d3-a456-426614174000",
            "name": "تنظيف الأسنان",
            "duration_minutes": 30,
            "price": "200.00",
            "currency": "SAR",
        },
    }


class TestLedgerGroundsIso24hTime(unittest.TestCase):
    def test_iso_datetime_yields_24h_fact_not_raw_string(self):
        facts = facts_from_tool_calls([_slots_call()])
        self.assertIn("15:00", facts)
        self.assertNotIn("2026-12-08T15:00:00+03:00", facts)
        self.assertNotIn("2026-12-08", facts)

    def test_label_time_still_passes_grounding(self):
        facts = facts_from_tool_calls([_slots_call()])
        self.assertIsNone(
            check_grounding(
                "معادك الثلاثاء 8 ديسمبر الساعة 3:00 م مع د. سارة أحمد",
                facts,
                [],
            )
        )

    def test_24h_hour_passes_grounding(self):
        # The R2 failure: quoting the ISO hour "15:00" used to fail
        # with "ungrounded numeral: 15".
        facts = facts_from_tool_calls([_slots_call()])
        self.assertIsNone(
            check_grounding(
                "معادك الثلاثاء 8 ديسمبر الساعة 15:00 مع د. سارة أحمد",
                facts,
                [],
            )
        )
        self.assertIsNone(
            check_grounding("تمام، الساعة 15 مناسبة", facts, [])
        )

    def test_wrong_24h_hour_still_fails(self):
        # The fact is the specific hour, not a blanket pass: 16:00 was
        # never offered.
        facts = facts_from_tool_calls([_slots_call()])
        reason = check_grounding("معادك الساعة 16:00", facts, [])
        self.assertIsNotNone(reason)
        self.assertIn("16", reason)

    def test_minutes_preserved(self):
        facts = facts_from_tool_calls(
            [
                _slots_call(
                    "2026-12-07T10:30:00+03:00",
                    "الاثنين 7 ديسمبر 2026، الساعة 10:30 ص",
                )
            ]
        )
        self.assertIn("10:30", facts)
        self.assertIsNone(check_grounding("معادك الساعة 10:30", facts, []))
        self.assertIsNotNone(check_grounding("معادك الساعة 11:30", facts, []))

    def test_date_only_iso_yields_no_time_fact(self):
        # A bare date ("2026-12-08") has no time of day: no "00:00"
        # fact may appear, and the date string itself stays excluded.
        facts = facts_from_tool_calls(
            [
                {
                    "name": "get_free_slots",
                    "status": "ok",
                    "result": {"date": "2026-12-08", "label": "الثلاثاء 8 ديسمبر 2026"},
                }
            ]
        )
        self.assertNotIn("00:00", facts)
        self.assertNotIn("2026-12-08", facts)
        self.assertIn("الثلاثاء 8 ديسمبر 2026", facts)

    def test_metadata_timestamp_yields_no_time_fact(self):
        # Live bug 2026-12-06 (trace d083f1f9): a metadata updated_at
        # must never ground a time — its hour is not an appointment.
        facts = facts_from_tool_calls(
            [
                {
                    "name": "get_my_appointments",
                    "status": "ok",
                    "result": {
                        "updated_at": "2026-12-05T10:00:00+03:00",
                        "created_at": "2026-12-05T09:00:00+03:00",
                    },
                }
            ]
        )
        self.assertNotIn("10:00", facts)
        self.assertNotIn("09:00", facts)
        self.assertNotIn("9:00", facts)

    def test_grouped_facts_carry_time_fact_and_dates(self):
        groups = grouped_facts_from_tool_calls([_slots_call()])
        self.assertIn("15:00", groups[0]["facts"])
        # The weekday check still sees the tool date.
        self.assertEqual(groups[0]["dates"], ["2026-12-08"])

    def test_bound_grounding_accepts_24h_time_with_weekday_and_doctor(self):
        calls = [_slots_call(), _lookup_call()]
        self.assertIsNone(
            check_bound_grounding(
                "معادك الثلاثاء 8 ديسمبر الساعة 15:00 مع د. سارة أحمد",
                calls,
                [],
            )
        )


class TestProposeAndReschedulePaths(unittest.TestCase):
    def test_propose_change_result_grounds_both_formats(self):
        facts = facts_from_tool_calls([_proposal_call()])
        self.assertIn("15:00", facts)
        self.assertIsNone(
            check_grounding("تمام، حجزت لك الثلاثاء 8 ديسمبر الساعة 3:00 م", facts, [])
        )
        self.assertIsNone(
            check_grounding("تمام، حجزت لك الثلاثاء 8 ديسمبر الساعة 15:00", facts, [])
        )

    def test_new_starts_at_grounds(self):
        # The verify.py live block (traces 50bb21dd / 29011cad):
        # proposal label "8:30 م" vs a check wanting ISO hour "20".
        # The reschedule proposal now grounds BOTH renderings.
        facts = facts_from_tool_calls(
            [
                {
                    "name": "propose_reschedule",
                    "status": "ok",
                    "result": {
                        "status": "proposed",
                        "proposal": {
                            "service_name": "تنظيف الأسنان",
                            "doctor_name": "د. سارة أحمد",
                            "label": "الثلاثاء 8 ديسمبر 2026، الساعة 3:00 م",
                            "starts_at": "2026-12-08T15:00:00+03:00",
                            "new_starts_at": "2026-12-09T20:30:00+03:00",
                            "new_label": "الأربعاء 9 ديسمبر 2026، الساعة 8:30 م",
                        },
                    },
                }
            ]
        )
        self.assertIn("20:30", facts)
        self.assertIsNone(
            check_grounding("المعاد الجديد الأربعاء 9 ديسمبر الساعة 8:30 م", facts, [])
        )
        self.assertIsNone(
            check_grounding("المعاد الجديد الأربعاء 9 ديسمبر الساعة 20:30", facts, [])
        )

    def test_appointment_view_grounds_both_formats(self):
        facts = facts_from_tool_calls(
            [
                {
                    "name": "get_my_appointments",
                    "status": "ok",
                    "result": {
                        "upcoming": [
                            {
                                "appointment_id": "123e4567-e89b-12d3-a456-426614174000",
                                "service_name": "تنظيف الأسنان",
                                "doctor_name": "د. سارة أحمد",
                                "status": "confirmed",
                                "starts_at": "2026-12-08T15:00:00+03:00",
                                "label": "الثلاثاء 8 ديسمبر 2026، الساعة 3:00 م",
                                "price": "200.00",
                                "currency": "SAR",
                            }
                        ],
                        "total_upcoming": 1,
                    },
                }
            ]
        )
        self.assertIn("15:00", facts)
        self.assertIsNone(
            check_grounding("عندك معاد تنظيف الثلاثاء 8 ديسمبر الساعة 3:00 م", facts, [])
        )
        self.assertIsNone(
            check_grounding("عندك معاد تنظيف الثلاثاء 8 ديسمبر الساعة 15:00", facts, [])
        )


class TestPriceDisplay(unittest.TestCase):
    def test_joined_display_arabic(self):
        text = _tool_result_text({"status": "ok", "result": _lookup_call()["result"]})
        shown = json.loads(text)
        self.assertEqual(shown["price_display"], "200 ريال")
        # Machine-readable fields are untouched.
        self.assertEqual(shown["price"], "200.00")
        self.assertEqual(shown["currency"], "SAR")

    def test_joined_display_english(self):
        text = _tool_result_text(
            {"status": "ok", "result": _lookup_call()["result"]}, "en"
        )
        self.assertEqual(json.loads(text)["price_display"], "200 SAR")

    def test_joined_display_nested_services(self):
        result = {
            "total_matches": 1,
            "services": [
                {"name": "تنظيف الأسنان", "price": "200.00", "currency": "SAR"},
                {"name": "فينير الأسنان", "price": "1500.50", "currency": "SAR"},
            ],
        }
        shown = json.loads(_tool_result_text({"status": "ok", "result": result}))
        self.assertEqual(shown["services"][0]["price_display"], "200 ريال")
        self.assertEqual(shown["services"][1]["price_display"], "1500.5 ريال")

    def test_joined_display_unknown_currency_falls_back_to_code(self):
        result = {"price": "200.00", "currency": "XYZ"}
        shown = json.loads(_tool_result_text({"status": "ok", "result": result}))
        self.assertEqual(shown["price_display"], "200 XYZ")

    def test_no_display_without_price(self):
        result = {"name": "تنظيف الأسنان", "duration_minutes": 30}
        shown = json.loads(_tool_result_text({"status": "ok", "result": result}))
        self.assertNotIn("price_display", shown)

    def test_error_outcome_has_no_display(self):
        text = _tool_result_text({"status": "error", "error": "service not found"})
        self.assertEqual(json.loads(text), {"error": "service not found"})

    def test_raw_result_dict_is_not_mutated(self):
        result = _lookup_call()["result"]
        _tool_result_text({"status": "ok", "result": result})
        self.assertNotIn("price_display", result)

    def test_joined_price_passes_grounding(self):
        # The joined value the model is told to copy grounds: "200"
        # matches the tool's "200.00" fact by Decimal equality, in
        # either surface form.
        facts = facts_from_tool_calls([_lookup_call()])
        self.assertIsNone(check_grounding("التنظيف بـ 200 ريال", facts, []))
        self.assertIsNone(check_grounding("التنظيف بـ 200 SAR", facts, []))
        # And the wrong price still fails.
        reason = check_grounding("التنظيف بـ 50 ريال", facts, [])
        self.assertIsNotNone(reason)
        self.assertIn("50", reason)


if __name__ == "__main__":
    unittest.main()
