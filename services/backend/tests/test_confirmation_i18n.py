"""Code-generated patient replies follow the clinic's response language.

The model replies in the clinic's language, but the replies generated in
code — booking confirmations, the slot-vanished note, the model-error
fallback — were hardcoded Arabic. An English patient got an Arabic
confirmation after an English conversation (live test, English video
run 4: turns 3 and 5 came back Arabic). These tests pin the English
rendering and the Arabic default (byte-identical to the old strings).
"""

import unittest
from datetime import datetime

from app.modules.ai.agents.clinic import booking_flow
from app.modules.ai.agents.clinic.tools._shared import (
    format_date_label,
    format_datetime_label,
    format_time_label,
)

# Sunday 6 December 2026, 18:00 Riyadh.
MOMENT = datetime(2026, 12, 6, 18, 0)
VIEW = {
    "service_name": "فينير الأسنان",
    "doctor_name": "د. سارة أحمد",
    "label": "الاحد 6 ديسمبر 2026، الساعة 6:00 م",
    "starts_at": "2026-12-06T18:00:00+03:00",
    "price": "1500.00",
    "currency": "SAR",
}


class TestDateTimeLabels(unittest.TestCase):
    def test_arabic_is_the_old_output(self):
        self.assertEqual(format_date_label(MOMENT), "الاحد 6 ديسمبر 2026")
        self.assertEqual(format_time_label(MOMENT), "6:00 م")
        self.assertEqual(
            format_datetime_label(MOMENT), "الاحد 6 ديسمبر 2026، الساعة 6:00 م"
        )

    def test_english_labels(self):
        self.assertEqual(format_date_label(MOMENT, "en"), "Sunday, 6 December 2026")
        self.assertEqual(format_time_label(MOMENT, "en"), "6:00 PM")
        self.assertEqual(
            format_datetime_label(MOMENT, "en"), "Sunday, 6 December 2026, 6:00 PM"
        )

    def test_am_and_unknown_language(self):
        self.assertEqual(format_time_label(datetime(2026, 12, 6, 9, 30), "en"), "9:30 AM")
        self.assertEqual(format_time_label(datetime(2026, 12, 6, 9, 30), "xx"), "9:30 ص")
        self.assertEqual(format_date_label(MOMENT, "xx"), "الاحد 6 ديسمبر 2026")


class TestConfirmationText(unittest.TestCase):
    def test_arabic_book_is_the_old_output(self):
        self.assertEqual(
            booking_flow.confirmation_text(
                action="book", view=VIEW, timezone="Asia/Riyadh"
            ),
            "تم تأكيد حجزك ✅ فينير الأسنان مع د. سارة أحمد، الاحد 6 ديسمبر 2026، الساعة 6:00 م — السعر: 1500.00 SAR.",
        )

    def test_arabic_reschedule_and_cancel(self):
        self.assertEqual(
            booking_flow.confirmation_text(
                action="reschedule", view=VIEW, timezone="Asia/Riyadh"
            ),
            "تم تغيير معادك ✅ فينير الأسنان مع د. سارة أحمد — المعاد الجديد الاحد 6 ديسمبر 2026، الساعة 6:00 م.",
        )
        self.assertEqual(
            booking_flow.confirmation_text(
                action="cancel", view=VIEW, timezone="Asia/Riyadh"
            ),
            "تم إلغاء معادك ✅ فينير الأسنان مع د. سارة أحمد، الاحد 6 ديسمبر 2026، الساعة 6:00 م.",
        )

    def test_english_book_rebuilds_the_label(self):
        # The view's stored label is Arabic — the English reply must
        # NOT reuse it.
        text = booking_flow.confirmation_text(
            action="book", view=VIEW, timezone="Asia/Riyadh", language="en"
        )
        self.assertEqual(
            text,
            "Your booking is confirmed ✅ فينير الأسنان with د. سارة أحمد, "
            "Sunday, 6 December 2026, 6:00 PM — Price: 1500.00 SAR.",
        )

    def test_english_reschedule_and_cancel(self):
        self.assertEqual(
            booking_flow.confirmation_text(
                action="reschedule", view=VIEW, timezone="Asia/Riyadh", language="en"
            ),
            "Your appointment has been moved ✅ فينير الأسنان with د. سارة أحمد "
            "— New time Sunday, 6 December 2026, 6:00 PM.",
        )
        self.assertEqual(
            booking_flow.confirmation_text(
                action="cancel", view=VIEW, timezone="Asia/Riyadh", language="en"
            ),
            "Your appointment has been cancelled ✅ فينير الأسنان with د. سارة أحمد, Sunday, 6 December 2026, 6:00 PM.",
        )

    def test_english_reschedule_has_no_price_line(self):
        view = dict(VIEW, price=None)
        text = booking_flow.confirmation_text(
            action="reschedule", view=view, timezone="Asia/Riyadh", language="en"
        )
        self.assertNotIn("Price", text)

    def test_unknown_language_falls_back_to_arabic(self):
        text = booking_flow.confirmation_text(
            action="book", view=VIEW, timezone="Asia/Riyadh", language="auto"
        )
        self.assertTrue(text.startswith("تم تأكيد حجزك"))


class TestSlotTakenText(unittest.TestCase):
    def test_arabic_is_the_old_output(self):
        self.assertEqual(
            booking_flow.slot_taken_text(alternatives=[], timezone="Asia/Riyadh"),
            "الوقت ده اتحجز للأسف قبل ما أكّد، ومفيش بديل في اليوم ده — تحب أدوّر لك في يوم تاني؟",
        )

    def test_english_sentence(self):
        self.assertEqual(
            booking_flow.slot_taken_text(
                alternatives=[], timezone="Asia/Riyadh", language="en"
            ),
            "Unfortunately that time was just taken, and there is no alternative "
            "that day — shall I look for another day?",
        )
        text = booking_flow.slot_taken_text(
            alternatives=[{"label": "الاحد 6 ديسمبر 2026، الساعة 7:00 م"}],
            timezone="Asia/Riyadh",
            language="en",
        )
        self.assertTrue(
            text.startswith(
                "Unfortunately that time was just taken before I could confirm"
            )
        )


if __name__ == "__main__":
    unittest.main()
