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
