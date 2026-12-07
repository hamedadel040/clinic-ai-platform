"""No-regex replacements: runner + ledger + trace + assistant tools.

Every check the old ``re`` patterns did is now plain string scanning.
These tests pin the behaviour that must survive the removal:

* time detection still finds "11:00" / "الساعة 11" and still does NOT
  match inside longer numbers ("110", "الساعة 110", "11:000");
* question detection still sees '؟' and '?';
* booking-claim detection still triggers on the same wording;
* UUID / ISO-date validation still accepts valid values and rejects
  invalid ones;
* phone digit matching still matches the same patients, with
  Arabic-Indic digits folded first.
"""

import unittest

from app.modules.ai.agents.clinic.assistant.tools import _digits_only as _assistant_digits
from app.modules.ai.agents.clinic.ledger import (
    _is_iso_date_prefix,
    _is_uuid_string,
    facts_from_tool_calls,
    grouped_facts_from_tool_calls,
)
from app.modules.ai.agents.clinic.runner import (
    _booking_proposal_missing,
    _has_booking_claim,
    _has_question,
    _has_time_of_day_word,
    _time_in_text,
)
from app.modules.ai.agents.clinic.trace import _digits_only as _trace_digits
from app.modules.ai.agents.clinic.trace import mask_phone


class TestTimeInText(unittest.TestCase):
    def test_hh_mm(self):
        self.assertTrue(_time_in_text("المتاح يوم الاثنين الساعة 9:00 ص."))
        self.assertTrue(_time_in_text("معادك 11:00 بكرة"))

    def test_sa3a_hour(self):
        self.assertTrue(_time_in_text("معادك بكرة الساعة 10."))
        self.assertTrue(_time_in_text("الساعة 9 صباحا"))

    def test_plain_number_does_not_match(self):
        self.assertFalse(_time_in_text("السعر 110 ريال"))
        self.assertFalse(_time_in_text("تمام، المعاد متاح."))

    def test_longer_number_after_sa3a_does_not_match(self):
        # "الساعة 110" is a 3-digit number, not an hour.
        self.assertFalse(_time_in_text("العدد 110 الساعة 110"))

    def test_longer_number_around_colon_does_not_match(self):
        self.assertFalse(_time_in_text("الكود 110:00"))
        self.assertFalse(_time_in_text("الوقت 11:000"))

    def test_short_time_does_not_match(self):
        self.assertFalse(_time_in_text("الوقت 9:0"))
        self.assertFalse(_time_in_text("الساعة"))


class TestQuestionAndTimeOfDay(unittest.TestCase):
    def test_question_marks(self):
        self.assertTrue(_has_question("تفضّل وقت الصبح ولا بالليل؟"))
        self.assertTrue(_has_question("morning or evening?"))
        self.assertFalse(_has_question("المعاد متاح الصبح."))

    def test_time_of_day_words(self):
        for word in ("الصبح", "صباح", "المسا", "بالليل", "الليل", "الظهر",
                     "العصر", "morning", "evening", "afternoon"):
            self.assertTrue(_has_time_of_day_word(f"تفضل {word}؟"), word)
        self.assertFalse(_has_time_of_day_word("تحب دكتور معين؟"))


class TestBookingClaim(unittest.TestCase):
    def test_claim_words(self):
        for word in ("تم الحجز", "تم حجز", "حجزت", "محجوز", "تم تأكيد",
                     "تم التاكيد", "booked", "confirmed"):
            self.assertTrue(_has_booking_claim(f"تمام {word}!"), word)

    def test_offer_is_not_a_claim(self):
        self.assertFalse(_has_booking_claim("المتاح يوم الاثنين الساعة 9:00 ص."))


class TestBookingProposalMissingBoundaries(unittest.TestCase):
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

    def test_sa3a_hour_triggers(self):
        self.assertTrue(
            _booking_proposal_missing(
                "أبغى أحجز تنظيف أسنان يوم الاثنين",
                None,
                [self._slots_call()],
                "المتاح يوم الاثنين الساعة 9.",
            )
        )

    def test_price_number_does_not_trigger(self):
        self.assertFalse(
            _booking_proposal_missing(
                "أبغى أحجز تنظيف أسنان يوم الاثنين",
                None,
                [self._slots_call()],
                "التنظيف سعره 110 ريال.",
            )
        )

    def test_claim_with_time_does_not_trigger(self):
        self.assertFalse(
            _booking_proposal_missing(
                "احجزلي فينير بكرة الساعة 10",
                None,
                [self._slots_call()],
                "تم الحجز! معادك بكرة الساعة 10.",
            )
        )


class TestLedgerIdOrDate(unittest.TestCase):
    def test_valid_uuid(self):
        self.assertTrue(_is_uuid_string("123e4567-e89b-12d3-a456-426614174000"))
        self.assertTrue(_is_uuid_string("ABCDEF12-3456-7890-ABCD-EF1234567890"))

    def test_invalid_uuid(self):
        self.assertFalse(_is_uuid_string("123e4567-e89b-12d3-a456-42661417400"))
        self.assertFalse(_is_uuid_string("123e4567-e89b-12d3-a456-4266141740000"))
        self.assertFalse(_is_uuid_string("123e4567e89b12d3a456426614174000"))
        self.assertFalse(_is_uuid_string("123e4567-e89b-12d3-a456-42661417400g"))
        self.assertFalse(_is_uuid_string("not-a-uuid"))
        self.assertFalse(_is_uuid_string(""))

    def test_iso_date_prefix(self):
        self.assertTrue(_is_iso_date_prefix("2026-12-07"))
        # A timestamp still counts: the old pattern was a prefix match.
        self.assertTrue(_is_iso_date_prefix("2026-12-07T09:00:00+03:00"))

    def test_iso_date_prefix_rejects(self):
        self.assertFalse(_is_iso_date_prefix("202-12-07"))
        self.assertFalse(_is_iso_date_prefix("2026/12/07"))
        self.assertFalse(_is_iso_date_prefix("2026-1-07"))
        self.assertFalse(_is_iso_date_prefix("2026-12-7"))
        self.assertFalse(_is_iso_date_prefix("not-a-date"))
        self.assertFalse(_is_iso_date_prefix(""))

    def test_facts_exclude_uuid_and_iso_date(self):
        calls = [
            {
                "name": "get_free_slots",
                "status": "ok",
                "result": {
                    "price": 200,
                    "service_id": "123e4567-e89b-12d3-a456-426614174000",
                    "date": "2026-12-07",
                    "label": "الاثنين 7 ديسمبر الساعة 9:00 ص",
                },
            }
        ]
        facts = facts_from_tool_calls(calls)
        self.assertIn("200", facts)
        self.assertIn("الاثنين 7 ديسمبر الساعة 9:00 ص", facts)
        self.assertNotIn("123e4567-e89b-12d3-a456-426614174000", facts)
        self.assertNotIn("2026-12-07", facts)

    def test_grouped_facts_dates(self):
        calls = [
            {
                "name": "get_free_slots",
                "status": "ok",
                "result": {
                    "starts_at": "2026-12-07T09:00:00+03:00",
                    "updated_at": "2026-12-05T10:00:00+03:00",
                },
            }
        ]
        groups = grouped_facts_from_tool_calls(calls)
        self.assertEqual(groups[0]["dates"], ["2026-12-07"])


class TestPhoneDigits(unittest.TestCase):
    def test_trace_digits_fold_arabic_indic(self):
        self.assertEqual(_trace_digits("+966 50-000-0001"), "966500000001")
        self.assertEqual(_trace_digits("٠٥٥٠٠٠٠٠٠١"), "0550000001")
        self.assertEqual(_trace_digits("٠٥٥-٠٠٠-٠٠٠١"), "0550000001")
        self.assertEqual(_trace_digits(""), "")

    def test_mask_phone(self):
        self.assertEqual(mask_phone("+966500000001"), "••••••0001")
        self.assertEqual(mask_phone("٠٥٥٠٠٠٠٠٠١"), "••••••0001")
        self.assertEqual(mask_phone("123"), "••••••123")
        self.assertIsNone(mask_phone(None))
        self.assertIsNone(mask_phone(""))

    def test_assistant_digits_fold_arabic_indic(self):
        self.assertEqual(_assistant_digits("+966 50-000-0001"), "966500000001")
        self.assertEqual(_assistant_digits("٠٥٥٠٠٠٠٠٠١"), "0550000001")
        # A typed Arabic-Indic query matches the stored Western row.
        self.assertIn(_assistant_digits("٠٥٥٠٠٠٠٠٠١"), _assistant_digits("0550000001"))


if __name__ == "__main__":
    unittest.main()
