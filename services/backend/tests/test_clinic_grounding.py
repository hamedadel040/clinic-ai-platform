"""Grounding tests — ported assertions from the store agent's grounding suite."""

import unittest

from app.modules.ai.agents.clinic.grounding import (
    check_grounding,
    check_unsourced_numerals,
    extract_numerals,
)


class TestExtractNumerals(unittest.TestCase):
    def test_arabic_indic_digits_fold(self):
        self.assertEqual(extract_numerals("السعر ٢٥٠ جنيه"), ["250"])

    def test_arabic_decimal_separator_folds(self):
        self.assertEqual(extract_numerals("٢٥٫٥"), ["25.5"])

    def test_no_numerals(self):
        self.assertEqual(extract_numerals("أهلًا بيك"), [])


class TestCheckGrounding(unittest.TestCase):
    def test_grounded_price_passes(self):
        self.assertIsNone(check_grounding("السعر 200 ريال", ["تنظيف الأسنان", "200", "SAR"]))

    def test_decimal_precision_matches(self):
        self.assertIsNone(check_grounding("السعر 25.5", ["25.50"]))

    def test_ungrounded_numeral_fails(self):
        reason = check_grounding("بنقفل الساعة 10", ["مواعيد العمل", "9", "5"])
        self.assertIsNotNone(reason)
        self.assertIn("10", reason)

    def test_numeral_inside_longer_number_does_not_match(self):
        # "3" must not match inside "135".
        self.assertIsNotNone(check_grounding("عايز 3 جلسات", ["135"]))

    def test_reply_without_numerals_passes(self):
        self.assertIsNone(check_grounding("أهلًا بيك، إزاي أقدر أساعدك؟", ["تنظيف الأسنان"]))


class TestCheckGroundingPatientEcho(unittest.TestCase):
    """Patient-echoed numerals are grounded even when tools ran.

    Live bug (2026-12-05): a patient said "بكرة الساعة 5 العصر", the
    model called get_free_slots (slots came back as "17:00") and replied
    "تمام، بكرة الساعة 5" — and the turn was withheld as
    "ungrounded numeral: 5". Echoing the patient's own hour is not
    inventing a fact.
    """

    def test_echo_of_current_message_allowed_with_tool_facts(self):
        self.assertIsNone(
            check_grounding(
                "تمام، بكرة الساعة 5",
                ["17:00"],
                "بكرة الساعة 5 العصر",
            )
        )

    def test_arabic_indic_echo_matches_western_patient_digit(self):
        self.assertIsNone(
            check_grounding("تمام، الساعة ٥", ["17:00"], "بكرة الساعة 5")
        )

    def test_history_echo_allowed(self):
        self.assertIsNone(
            check_grounding(
                "تمام، الساعة 5",
                ["17:00"],
                ["عايز أحجز الساعة 5", "بكرة الساعة 5 العصر"],
            )
        )

    def test_invented_number_still_blocked(self):
        reason = check_grounding("تمام، الساعة 7", ["17:00"], "بكرة الساعة 5")
        self.assertIsNotNone(reason)
        self.assertIn("7", reason)

    def test_echo_does_not_ground_other_numbers(self):
        reason = check_grounding(
            "تمام، الساعة 5 والسعر 300", ["200"], "بكرة الساعة 5"
        )
        self.assertIsNotNone(reason)
        self.assertIn("300", reason)


class TestCheckUnsourcedNumerals(unittest.TestCase):
    def test_echo_of_patient_numbers_allowed(self):
        self.assertIsNone(
            check_unsourced_numerals("تمام، الساعة 5", "عايز أحجز الساعة 5")
        )

    def test_zero_allowed(self):
        self.assertIsNone(check_unsourced_numerals("مفيش مواعيد 0", "فيه مواعيد؟"))

    def test_invented_price_blocked(self):
        reason = check_unsourced_numerals("الفينير بـ 1500 ريال", "بكام الفينير؟")
        self.assertIsNotNone(reason)

    def test_arabic_indic_echo_matches(self):
        self.assertIsNone(check_unsourced_numerals("تمام، 14 يوم", "بعد ١٤ يوم؟"))


if __name__ == "__main__":
    unittest.main()
