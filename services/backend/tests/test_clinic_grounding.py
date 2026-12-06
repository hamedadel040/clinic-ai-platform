"""Grounding tests — ported assertions from the store agent's grounding suite."""

import unittest

from app.modules.ai.agents.clinic.grounding import (
    check_bound_grounding,
    check_grounding,
    check_numeric_gate,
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


class TestCheckBoundGrounding(unittest.TestCase):
    """Price binding: the numeral must match the NAMED service's facts.

    Live smoke eval 2026-12-06: "سعر الفينير عندنا 1500 ريال" and
    "سعر التنظيف عندنا 200 ريال" were withheld — "price numeral 1500
    not bound to any looked-up service" — even though prefetch's
    lookup_service had returned the exact price. The old rule demanded
    EVERY word in a 3-word window be a service word, so filler words
    ("عندنا") and duration words ("دقيقة") between the name and the
    price failed the reply. The rule now binds a price to the service
    named NEAREST to it; a price attributed to the wrong service is
    still blocked, and so is a price attributed to a service that was
    never looked up at all.
    """

    def _calls(self, *services):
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

    def test_price_with_filler_words_passes(self):
        # The exact live failure: "عندنا" between the name and the price.
        calls = self._calls(("فينير الأسنان", "1500.00", 60))
        self.assertIsNone(
            check_bound_grounding("سعر الفينير عندنا 1500 ريال", calls)
        )

    def test_cleaning_price_with_filler_words_passes(self):
        calls = self._calls(("تنظيف الأسنان", "200.00", 30))
        self.assertIsNone(
            check_bound_grounding("سعر التنظيف عندنا 200 ريال", calls)
        )

    def test_booking_style_duration_and_price_passes(self):
        # The live booking failure: duration words before the price.
        calls = self._calls(("تنظيف الأسنان", "200.00", 30))
        self.assertIsNone(
            check_bound_grounding(
                "التنظيف عندنا بياخد 30 دقيقه وسعره 200 ريال", calls
            )
        )

    def test_two_prices_each_bound_to_its_service(self):
        calls = self._calls(
            ("تنظيف الأسنان", "200.00", 30),
            ("فينير الأسنان", "1500.00", 60),
        )
        self.assertIsNone(
            check_bound_grounding(
                "الفينير سعره 1500 ريال والتنظيف سعره 200 ريال", calls
            )
        )

    def test_bare_price_without_service_name_falls_back(self):
        calls = self._calls(("تنظيف الأسنان", "200.00", 30))
        self.assertIsNone(check_bound_grounding("سعره 200 ريال", calls))

    def test_price_with_bold_markdown_service_name_passes(self):
        # Live re-eval 2026-12-06: the book-slot reply proposed
        # correctly but was withheld — "**تنظيف" did not match
        # "تنظيف" because the bold markers clung to the word.
        calls = self._calls(("تنظيف الأسنان", "200.00", 30))
        self.assertIsNone(
            check_bound_grounding(
                "أبشر، **تنظيف الأسنان** عندنا بـ 200 ريال.", calls
            )
        )

    def test_bold_unlooked_up_service_still_blocked(self):
        # Markdown must not smuggle an unlooked-up service through.
        calls = self._calls(("تنظيف الأسنان", "200.00", 30))
        reason = check_bound_grounding(
            "سعر **الفينير** عندنا 200 ريال", calls
        )
        self.assertIsNotNone(reason)
        self.assertIn("200", reason)

    def test_unlooked_up_service_with_filler_words_still_blocked(self):
        # The P1+P2 regression (test_cross_service_price_fails): the
        # reply names veneer, but only cleaning was looked up. The
        # flat check alone would pass — 200 IS in cleaning's facts —
        # so the binding rule must fail it, filler words or not.
        calls = self._calls(("تنظيف الأسنان", "200.00", 30))
        reason = check_bound_grounding(
            "سعر الفينير عندنا 200 ريال", calls
        )
        self.assertIsNotNone(reason)
        self.assertIn("200", reason)

    def test_cross_service_price_still_blocked(self):
        # 500 is cleaning's price; attributing it to veneer must fail.
        calls = self._calls(
            ("تنظيف الأسنان", "500.00", 30),
            ("فينير الأسنان", "1500.00", 60),
        )
        reason = check_bound_grounding("الفينير بـ 500 ريال", calls)
        self.assertIsNotNone(reason)
        self.assertIn("500", reason)

    def test_swapped_prices_blocked(self):
        calls = self._calls(
            ("تنظيف الأسنان", "200.00", 30),
            ("فينير الأسنان", "1500.00", 60),
        )
        reason = check_bound_grounding(
            "الفينير سعره 200 ريال والتنظيف سعره 1500 ريال", calls
        )
        self.assertIsNotNone(reason)
        self.assertIn("200", reason)

    def test_invented_price_still_blocked(self):
        calls = self._calls(
            ("تنظيف الأسنان", "200.00", 30),
            ("فينير الأسنان", "1500.00", 60),
        )
        reason = check_bound_grounding("سعر الفينير عندنا 3000 ريال", calls)
        self.assertIsNotNone(reason)
        self.assertIn("3000", reason)

    def test_numeric_gate_path_passes_live_price_reply(self):
        # End to end through the gate the turn runs: prefetch lookup +
        # the model's natural reply.
        calls = self._calls(("فينير الأسنان", "1500.00", 60))
        self.assertIsNone(
            check_numeric_gate(
                "سعر الفينير عندنا 1500 ريال", calls, ["بكام الفينير؟"]
            )
        )


if __name__ == "__main__":
    unittest.main()
