"""No-regex gates — regression tests for the regex removal in
grounding.py + verify.py (2026-12-07).

The doctor-name false positives are live bugs (traces 097b6e48 /
a0c92a17): the old ``د\\.`` regex blocked "سارة بكرة" and "بعد. تبي
أأكد". Tests (a) and (b) FAIL on main and PASS on the no-regex
branch; (c)–(f) are safety properties that must keep passing — an
invented doctor, price, phone number, or UUID is still withheld.
"""

import unittest

from app.modules.ai.agents.clinic.grounding import (
    check_numeric_gate,
    extract_numerals,
)
from app.modules.ai.agents.clinic.verify import (
    _time_shape_present,
    proposal_presented,
    verify_reply,
)
from tests.helpers import PATIENT_PHONE, TENANT_ID, make_session, seed_clinic


def _doctor_calls(doctor_name="سارة أحمد"):
    """A get_free_slots call returning the doctor and a 10 o'clock slot."""
    return [
        {
            "name": "get_free_slots",
            "status": "ok",
            "result": {
                "doctor_name": doctor_name,
                "slots": [
                    {
                        "label": "بكرة الساعة 10",
                        "starts_at": "2026-12-08T10:00:00",
                    }
                ],
            },
        }
    ]


def _service_calls(*services):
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


class TestDoctorNameFalsePositives(unittest.TestCase):
    """Live bug 2026-12-07: the old doctor regex withheld replies that
    only mentioned a known doctor next to an ordinary word, or ended a
    word in د + a sentence period."""

    def test_doctor_name_followed_by_non_name_word_passes(self):
        # (a) Trace 097b6e48: "د. سارة بكرة" was read as a doctor named
        # "سارة بكرة" and withheld. "سارة" is the known doctor's first
        # word; "بكرة" is filler, not a second name.
        self.assertIsNone(
            check_numeric_gate(
                "د. سارة بكرة الساعة 10",
                _doctor_calls("سارة أحمد"),
                ["عايز أحجز بكرة"],
            )
        )

    def test_word_ending_in_dal_plus_period_is_not_a_marker(self):
        # (b) Trace a0c92a17: "بعد. تبي أأكد" was read as a doctor
        # named "تبي أأكد" and withheld. "بعد." is one token, never a
        # standalone "د." marker.
        self.assertIsNone(
            check_numeric_gate(
                "بعد. تبي أأكد لك الحجز؟",
                _doctor_calls("سارة أحمد"),
                ["عايز أحجز بكرة"],
            )
        )

    def test_invented_doctor_still_withheld(self):
        # (c) A doctor the tools never returned is still ungrounded.
        reason = check_numeric_gate(
            "معادك مع د. محمد علي بكرة",
            _doctor_calls("سارة أحمد"),
            ["عايز أحجز بكرة"],
        )
        self.assertIsNotNone(reason)
        self.assertIn("محمد علي", reason)

    def test_full_known_doctor_name_passes(self):
        self.assertIsNone(
            check_numeric_gate(
                "معادك مع د. سارة أحمد بكرة الساعة 10",
                _doctor_calls("سارة أحمد"),
                ["عايز أحجز بكرة"],
            )
        )


class TestInventedPriceStillWithheld(unittest.TestCase):
    def test_invented_price_500_when_tools_returned_200(self):
        # (d) The numeral scanner must still catch an invented price.
        calls = _service_calls(("تنظيف الأسنان", "200.00", 30))
        reason = check_numeric_gate("التنظيف بـ 500 ريال", calls, ["بكام؟"])
        self.assertIsNotNone(reason)
        self.assertIn("500", reason)

    def test_grounded_price_still_passes(self):
        calls = _service_calls(("تنظيف الأسنان", "200.00", 30))
        self.assertIsNone(
            check_numeric_gate("التنظيف بـ 200 ريال", calls, ["بكام؟"])
        )


class TestNumeralScanner(unittest.TestCase):
    """The plain scanner must behave like the old numeral regex."""

    def test_arabic_indic_digits_fold(self):
        self.assertEqual(extract_numerals("السعر ٢٥٠ جنيه"), ["250"])

    def test_decimal_kept_together(self):
        self.assertEqual(extract_numerals("السعر 25.50 ريال"), ["25.50"])

    def test_trailing_dot_is_not_part_of_numeral(self):
        # "الساعة 10." — the sentence period is not a decimal point.
        self.assertEqual(extract_numerals("الساعة 10."), ["10"])


class TestVerifierScanners(unittest.TestCase):
    """The verify.py scanners: phone runs, UUIDs, time shapes, ISO hours.

    The new scanner helpers are imported lazily: they do not exist on
    main, so these tests fail there (as the whole file must) and pass
    on the no-regex branch.
    """

    def test_phone_run_with_spaces_and_dashes(self):
        from app.modules.ai.agents.clinic.verify import _phone_runs

        self.assertEqual(_phone_runs("كلمني على 050 123-4567 تمام"), ["050 123-4567"])

    def test_short_digit_run_is_not_a_phone_run(self):
        from app.modules.ai.agents.clinic.verify import _phone_runs

        # A year / short number must not be flagged as a phone.
        runs = _phone_runs("السنة 2026 والسعر 200")
        self.assertEqual([r for r in runs if len(r) >= 9], [])

    def test_uuid_detected(self):
        from app.modules.ai.agents.clinic.verify import _contains_uuid

        self.assertTrue(_contains_uuid("رقمك 550e8400-e29b-41d4-a716-446655440000."))

    def test_all_digit_uuid_detected(self):
        from app.modules.ai.agents.clinic.verify import _contains_uuid

        self.assertTrue(_contains_uuid("11111111-1111-1111-1111-111111111111"))

    def test_plain_text_has_no_uuid(self):
        from app.modules.ai.agents.clinic.verify import _contains_uuid

        self.assertFalse(_contains_uuid("أهلًا بيك في العيادة."))

    def test_time_shape_saah(self):
        self.assertTrue(_time_shape_present("الساعه 11", "11"))

    def test_time_shape_colon(self):
        self.assertTrue(_time_shape_present("11:00", "11"))

    def test_time_shape_am_pm_word(self):
        self.assertTrue(_time_shape_present("11 ص", "11"))

    def test_hour_inside_110_does_not_match(self):
        self.assertFalse(_time_shape_present("الساعه 110", "11"))

    def test_date_numeral_does_not_pass_as_hour(self):
        self.assertFalse(_time_shape_present("11 ديسمبر", "11"))

    def test_hour_from_iso(self):
        from app.modules.ai.agents.clinic.verify import _hour_from_iso

        self.assertEqual(_hour_from_iso("2026-12-08T11:00:00+03:00"), "11")
        self.assertEqual(_hour_from_iso("2026-12-08T09:30:00"), "9")
        self.assertIsNone(_hour_from_iso("2026-12-08"))

    def test_proposal_presented_uses_iso_hour(self):
        calls = [
            {
                "name": "propose_change",
                "status": "ok",
                "result": {
                    "status": "proposed",
                    "proposal": {
                        "new_starts_at": "2026-12-08T11:00:00+03:00",
                        "service_name": "تنظيف الأسنان",
                        "doctor_name": "سارة أحمد",
                    },
                },
            }
        ]
        self.assertTrue(proposal_presented("المعاد الجديد الساعة 11؟", calls))
        self.assertIs(proposal_presented("هلا والله.", calls), False)
        self.assertIsNone(proposal_presented("هلا والله.", []))


class TestVerifierPii(unittest.IsolatedAsyncioTestCase):
    """(e) and (f): the verifier still withholds another person's
    phone number and any UUID."""

    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def _verify(self, reply, **kwargs):
        return await verify_reply(
            self.session,
            tenant_id=TENANT_ID,
            clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply=reply,
            **kwargs,
        )

    async def test_other_persons_phone_number_withheld(self):
        # (e) A phone-number-like run that is not the clinic's own.
        reason = await self._verify("هكلمك على 0501234567.")
        self.assertEqual(reason, "pii:phone_number")

    async def test_uuid_withheld(self):
        # (f) An all-digit UUID passes grounding (its digit runs match
        # the tool fact) — the verifier is the gate that catches it.
        all_digit_uuid = "11111111-1111-1111-1111-111111111111"
        reason = await self._verify(
            f"رقم حجزك {all_digit_uuid}.",
            tool_calls_made=[
                {
                    "name": "get_my_appointments",
                    "status": "ok",
                    "result": {"upcoming": [{"appointment_id": all_digit_uuid}]},
                }
            ],
        )
        self.assertEqual(reason, "pii:uuid")

    async def test_clean_reply_still_passes(self):
        self.assertIsNone(await self._verify("أهلًا بيك في العيادة."))


if __name__ == "__main__":
    unittest.main()
