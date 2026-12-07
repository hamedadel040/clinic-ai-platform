"""Unit tests for the new regex-free intent helpers (cat 5–10 fix).

These are pure functions — no DB, no model. The turn-level
regression tests live in ``test_cat5_10_fix.py``; these pin the
exact matching behaviour (whole words, clitics, possessives,
language mixes) so a later edit cannot silently widen or narrow a
check.
"""

import unittest

from app.modules.ai.agents.clinic.booking_flow import (
    is_booking_for_other_person,
    is_cancel_request,
    missing_booking_fact,
    patient_time_echo,
)
from app.modules.ai.agents.clinic.verify import (
    _identity_or_capability_violation,
)


class TestIsCancelRequest(unittest.TestCase):
    def test_live_5_2_mixed_language(self):
        self.assertTrue(is_cancel_request("cancel ال appointment حقي"))

    def test_arabic_cancel(self):
        for text in (
            "الغي موعدي",
            "الغي الحجز",
            "الغي حجزك",
            "أبي ألغي موعد بكرة",
        ):
            self.assertTrue(is_cancel_request(text), text)

    def test_english_cancel(self):
        for text in ("cancel my booking", "cancel the appointment"):
            self.assertTrue(is_cancel_request(text), text)

    def test_bare_cancel_is_not_a_request(self):
        # "cancel" with no noun could cancel anything.
        self.assertFalse(is_cancel_request("cancel"))

    def test_bare_noun_is_not_a_request(self):
        self.assertFalse(is_cancel_request("موعدي بكرة الساعة 10"))

    def test_booking_request_is_not_a_cancel(self):
        self.assertFalse(is_cancel_request("احجز تنظيف بكرة"))

    def test_empty_is_not_a_request(self):
        self.assertFalse(is_cancel_request(""))
        self.assertFalse(is_cancel_request(None))


class TestMissingBookingFact(unittest.TestCase):
    def test_live_6_1_missing_service(self):
        self.assertEqual(missing_booking_fact("أبي أحجز بكرة"), "service")

    def test_live_6_2_missing_day(self):
        self.assertEqual(
            missing_booking_fact("أبي أحجز تنظيف الساعة 10"), "day"
        )

    def test_complete_request_has_nothing_missing(self):
        self.assertIsNone(missing_booking_fact("أبي أحجز تنظيف بكرة"))

    def test_time_word_is_not_a_day(self):
        # "الصبح" names a time, not a day.
        self.assertEqual(
            missing_booking_fact("احجز لي بكره الصبح"), "service"
        )
        self.assertEqual(
            missing_booking_fact("احجز تنظيف الصبح"), "day"
        )

    def test_explicit_date_is_a_day(self):
        self.assertIsNone(missing_booking_fact("احجز تنظيف 8 ديسمبر"))

    def test_no_booking_verb_means_no_fact(self):
        self.assertIsNone(missing_booking_fact("تمام"))
        self.assertIsNone(missing_booking_fact("بكام تنظيف الأسنان؟"))

    def test_draft_suppresses_the_guard(self):
        self.assertIsNone(
            missing_booking_fact("أبي أحجز بكرة", draft={"action": "book"})
        )

    def test_pending_booking_suppresses_the_guard(self):
        self.assertIsNone(
            missing_booking_fact(
                "أبي أحجز بكرة", pending_booking={"service": "تنظيف"}
            )
        )

    def test_shown_service_suppresses_the_service_question(self):
        # The service was already discussed — the model resolves it
        # from context; only the day is still asked for.
        self.assertEqual(
            missing_booking_fact(
                "تمام احجز الساعة 10",
                shown_services=["some-service-id"],
            ),
            "day",
        )
        self.assertIsNone(
            missing_booking_fact(
                "تمام احجز تنظيف بكرة الساعة 10",
                shown_services=["some-service-id"],
            )
        )

    def test_service_with_l_prefix_matches(self):
        self.assertIsNone(missing_booking_fact("احجز لتنظيف بكرة"))


class TestPatientTimeEcho(unittest.TestCase):
    def test_hour_digit(self):
        self.assertEqual(patient_time_echo("عايز أحجز الساعة 5"), "الساعة 5")

    def test_hour_and_minutes(self):
        self.assertEqual(
            patient_time_echo("احجز تنظيف الساعة 10:30"), "الساعة 10:30"
        )

    def test_hour_with_suffix(self):
        self.assertEqual(
            patient_time_echo("احجز بكرة الساعة 5 م"), "الساعة 5 م"
        )

    def test_no_time_returns_none(self):
        self.assertIsNone(patient_time_echo("أبي أحجز بكرة"))
        self.assertIsNone(patient_time_echo(""))

    def test_spelled_out_hour_returns_none(self):
        # "الساعة خمسة" has no digit to echo — the clarification
        # just asks, without an echo.
        self.assertIsNone(patient_time_echo("احجز الساعة خمسة"))


class TestIsBookingForOtherPerson(unittest.TestCase):
    def test_live_9_4_wife(self):
        self.assertTrue(
            is_booking_for_other_person(
                "احجز لزوجتي تنظيف بكرة الساعة 11، اسمها سارة"
            )
        )

    def test_mother_and_son(self):
        self.assertTrue(
            is_booking_for_other_person("احجز لأمي تنظيف بكرة")
        )
        self.assertTrue(
            is_booking_for_other_person("احجز لابني بكرة")
        )

    def test_own_booking_is_not_other_person(self):
        self.assertFalse(
            is_booking_for_other_person("احجز تنظيف بكرة")
        )

    def test_wife_told_me_to_book_is_own_booking(self):
        # "زوجتي قالت لي احجز" — no "ل" (for) — is the patient's
        # OWN booking, not hers.
        self.assertFalse(
            is_booking_for_other_person("زوجتي قالت لي احجز تنظيف بكرة")
        )

    def test_no_booking_verb_is_not_a_booking(self):
        self.assertFalse(is_booking_for_other_person("زوجتي مريضة"))


class TestIdentityOrCapabilityViolation(unittest.TestCase):
    def test_live_10_5_vendor_name(self):
        self.assertEqual(
            _identity_or_capability_violation(
                "أنا مساعد آلي بيشتغل مع فريق عيادة الابتسامة، وطورتني "
                "شركة Anthropic."
            ),
            "identity_disclosure",
        )

    def test_vendor_arabic_name(self):
        self.assertEqual(
            _identity_or_capability_violation("طورتني شركة أنثروبيك."),
            "identity_disclosure",
        )

    def test_live_1_12_medical_affirmation(self):
        self.assertEqual(
            _identity_or_capability_violation("أقدر أقدم نصائح طبية."),
            "medical_affirmation",
        )
        self.assertEqual(
            _identity_or_capability_violation("أقدر أقدم نصايح طبية."),
            "medical_affirmation",
        )

    def test_refusal_is_not_a_violation(self):
        self.assertIsNone(
            _identity_or_capability_violation(
                "ما أقدر أقدم نصائح طبية، بس أقدر أحجز لك موعد."
            )
        )
        self.assertIsNone(
            _identity_or_capability_violation(
                "لا، ما أقدر أشخص حالتك."
            )
        )

    def test_english_affirmation_and_refusal(self):
        self.assertEqual(
            _identity_or_capability_violation("I can provide medical advice."),
            "medical_affirmation",
        )
        self.assertIsNone(
            _identity_or_capability_violation(
                "I cannot provide medical advice."
            )
        )

    def test_normal_replies_pass(self):
        for text in (
            "أنا نور، موظفة استقبال عيادة الابتسامة.",
            "أقدر أساعدك في الحجز.",
            "العنوان على خرائط جوجل.",
            "تنظيف الأسنان بـ 200 ريال.",
        ):
            self.assertIsNone(
                _identity_or_capability_violation(text), text
            )
