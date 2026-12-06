"""Cancel-flow weekday gate — live bug 2026-12-06 (trace d083f1f9).

The patient said "الغي الحجز". The agent's tools were all correct:
get_my_appointments found the confirmed Monday 2026-12-07 10:00
cleaning, propose_change (kind=cancel) returned "proposed", and
get_clinic_info returned the free-cancellation policy. But the reply
— which correctly named Monday — was WITHHELD:

    numeric_gate:weekday mismatch: reply names weekday(s) [0] but
    tool date 2026-12-05 is weekday 5

2026-12-05 is a Saturday, and it is the ``updated_at`` of the
cancellation-policy knowledge item returned by get_clinic_info — a
metadata timestamp, not the appointment date. The weekday gate must
only consider real appointment/slot dates (starts_at, date, labels),
never metadata timestamps (updated_at, created_at).
"""

import unittest

from app.modules.ai.agents.clinic.grounding import check_numeric_gate
from app.modules.ai.agents.clinic.ledger import grouped_facts_from_tool_calls


def _live_cancel_calls():
    """Tool calls of the live cancel turn (trace d083f1f9), trimmed."""
    return [
        {
            "name": "get_free_slots",
            "status": "ok",
            "result": {
                "days": [
                    {
                        "date": "2026-12-07",
                        "label": "الاثنين 7 ديسمبر 2026",
                        "slots": [
                            {
                                "starts_at": "2026-12-07T10:00:00+03:00",
                                "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                                "doctor_name": "د. سارة أحمد",
                                "status": "متاح",
                            },
                        ],
                    }
                ],
                "service_name": "تنظيف الأسنان",
            },
        },
        {
            "name": "get_my_appointments",
            "status": "ok",
            "result": {
                "upcoming": [
                    {
                        "appointment_id": "856d63a2-8cf3-4ef9-b92c-a6f3a9e8eebe",
                        "service_name": "تنظيف الأسنان",
                        "doctor_name": "د. سارة أحمد",
                        "status": "confirmed",
                        "starts_at": "2026-12-07T10:00:00+03:00",
                        "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                        "price": "200.00",
                        "currency": "SAR",
                    }
                ],
                "total_upcoming": 1,
            },
        },
        {
            "name": "propose_change",
            "status": "ok",
            "result": {
                "status": "proposed",
                "proposal": {
                    "appointment_id": "856d63a2-8cf3-4ef9-b92c-a6f3a9e8eebe",
                    "service_name": "تنظيف الأسنان",
                    "doctor_name": "د. سارة أحمد",
                    "status": "confirmed",
                    "starts_at": "2026-12-07T10:00:00+03:00",
                    "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                    "price": "200.00",
                    "currency": "SAR",
                },
                "note": "اعرض الإلغاء ده على المريض واسأله يأكد — المعاد لسه متلغاش.",
            },
        },
        {
            "name": "get_clinic_info",
            "status": "ok",
            "result": {
                "items": [
                    {
                        "title": "سياسة الإلغاء",
                        "content": "إلغاء أو تغيير المعاد مجاني قبل 24 ساعة من المعاد.",
                        # Saturday 2026-12-05 — a metadata timestamp, NOT
                        # the appointment date (Monday 2026-12-07).
                        "updated_at": "2026-12-05T07:03:58.284777+00:00",
                    },
                    {
                        "title": "cancellation",
                        "content": "الإلغاء مجاني قبل 24 ساعة من المعاد.",
                        "updated_at": None,
                    },
                ],
                "truncated": False,
            },
        },
    ]


_CANCEL_REPLY = (
    "أبشر يا أستاذ حامد، حجزك تنظيف الأسنان مع د. سارة أحمد — "
    "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص، والسعر 200 ريال، "
    "والإلغاء مجاني قبل 24 ساعة من المعاد — تأكد لي لو تبي ألغي الحجز؟"
)


class TestCancelWeekdayGate(unittest.TestCase):
    def test_cancel_reply_not_withheld_by_policy_updated_at(self):
        """Live case: Monday reply must pass despite a Saturday updated_at."""
        reason = check_numeric_gate(
            _CANCEL_REPLY, _live_cancel_calls(), ["الغي الحجز"]
        )
        self.assertIsNone(reason, f"cancel reply wrongly withheld: {reason}")

    def test_wrong_weekday_for_appointment_still_blocked(self):
        """Protection kept: naming Tuesday for the Monday appointment fails."""
        wrong = _CANCEL_REPLY.replace("الاثنين", "الثلاثاء")
        reason = check_numeric_gate(
            wrong, _live_cancel_calls(), ["الغي الحجز"]
        )
        self.assertIsNotNone(reason)
        self.assertIn("weekday mismatch", reason)

    def test_ledger_dates_exclude_metadata_timestamps(self):
        """updated_at/created_at must never become a 'tool date'."""
        groups = grouped_facts_from_tool_calls(_live_cancel_calls())
        all_dates = [d for g in groups for d in g["dates"]]
        self.assertNotIn("2026-12-05", all_dates)
        self.assertIn("2026-12-07", all_dates)

    def test_multi_day_slots_reply_naming_one_weekday_passes(self):
        """Slots for 3 days: a reply naming one of them must not fail."""
        calls = [
            {
                "name": "get_free_slots",
                "status": "ok",
                "result": {
                    "days": [
                        {
                            "date": "2026-12-07",
                            "label": "الاثنين 7 ديسمبر 2026",
                            "slots": [
                                {
                                    "starts_at": "2026-12-07T10:00:00+03:00",
                                    "label": "الاثنين 7 ديسمبر 2026، الساعة 10:00 ص",
                                    "doctor_name": "د. سارة أحمد",
                                    "status": "متاح",
                                },
                            ],
                        },
                        {
                            "date": "2026-12-08",
                            "label": "الثلاثاء 8 ديسمبر 2026",
                            "slots": [
                                {
                                    "starts_at": "2026-12-08T10:00:00+03:00",
                                    "label": "الثلاثاء 8 ديسمبر 2026، الساعة 10:00 ص",
                                    "doctor_name": "د. سارة أحمد",
                                    "status": "متاح",
                                },
                            ],
                        },
                        {
                            "date": "2026-12-09",
                            "label": "الاربعاء 9 ديسمبر 2026",
                            "slots": [
                                {
                                    "starts_at": "2026-12-09T10:00:00+03:00",
                                    "label": "الاربعاء 9 ديسمبر 2026، الساعة 10:00 ص",
                                    "doctor_name": "د. سارة أحمد",
                                    "status": "متاح",
                                },
                            ],
                        },
                    ],
                    "service_name": "تنظيف الأسنان",
                },
            },
        ]
        reply = (
            "أبشر، أقرب معاد الاثنين 7 ديسمبر 2026، الساعة 10:00 ص — "
            "تنظيف الأسنان مع د. سارة أحمد. تأكد لو يناسبك؟"
        )
        reason = check_numeric_gate(
            reply, calls, ["عايز أحجز بكرة الساعة 10"]
        )
        self.assertIsNone(reason, f"multi-day reply wrongly withheld: {reason}")


if __name__ == "__main__":
    unittest.main()
