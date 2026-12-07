"""No-regex tests for the medical / tokenization / prefetch / folding code.

Hamed ordered: no regex in the agent. The four modules below were
rewritten with plain string matching — these tests pin the behaviour
the regex versions had, so a future change cannot silently weaken the
medical backstop, the tokenizer, the day parser, or the fold.

Golden values were captured from the regex implementations before the
rewrite (same inputs, same outputs).
"""

import unittest
from datetime import UTC, datetime
from pathlib import Path

from app.modules.ai.agents.clinic.booking_flow import _tokens
from app.modules.ai.agents.clinic.medical import (
    classify_medical,
    draft_contains_medical_advice,
    is_medical_question,
)
from app.modules.ai.agents.clinic.prefetch import _words, parse_day
from app.modules.ai.agents.clinic.tools._shared import _fold_arabic


class TestDraftScanStillCatchesDosage(unittest.TestCase):
    def test_known_medical_advice_phrase_still_detected(self):
        for draft in (
            "خد حبتين مسكن كل 6 ساعات",
            "تناول حبتين من المسكن يوميا",
            "You should take two painkillers a day",
            "take 500 mg of ibuprofen",
            "take two pills every 6 hours",
            "you have an infection",
            "خد المسكن",
            "تناول قرصين كل 8 ساعات",
            "you've got a cavity",
            "it's gingivitis",
            "خد ٥٠٠ مجم مسكن",
            "اشرب دوا",
            "خد حبه كل يوم",
            "2 حبه",
            "painkillers twice a day",
            "one pill every 6 hours",
            "take aspirin",
            "خد علاج",
        ):
            self.assertTrue(draft_contains_medical_advice(draft), draft)

    def test_benign_booking_message_still_not_flagged(self):
        for draft in (
            "عايز أحجز تنظيف بكرة",
            "بكام الفينير؟",
            "مواعيد العمل إيه؟",
            "تنظيف الأسنان بـ 200 ريال",
            "متقلقش، الحجز متأكد بكرة الساعة 5",
            "اغسل أسنانك مرتين في اليوم",
            "الفينير بياخد جلستين",
            "العلاج بياخد وقت",
            "الفينير بياخد قد ايه",
        ):
            self.assertFalse(draft_contains_medical_advice(draft), draft)


class TestMedicalWordBoundaries(unittest.TestCase):
    def test_boundary_only_stems_do_not_false_positive(self):
        # "دم" inside "مقدمة", "حمل" inside "حملة", "خد" inside
        # "بياخد", "back" inside "background", "head" inside "ahead".
        for text in (
            "دي مقدمة عن خدماتكم",
            "عايز أحجز كشف",
            "عندكم حملة تخفيضات؟",
            "الفينير بياخد قد إيه؟",
            "background check",
            "ahead of time",
            "Where is the clinic?",
        ):
            self.assertFalse(is_medical_question(text), text)
            self.assertIsNone(classify_medical(text), text)

    def test_real_mentions_still_gate(self):
        self.assertTrue(is_medical_question("خدي بيوجعني"))
        self.assertTrue(is_medical_question("عندي ألم في الخد"))
        self.assertTrue(is_medical_question("عندي حمل"))
        self.assertTrue(is_medical_question("هل الفينير مناسب للحامل؟"))
        self.assertTrue(is_medical_question("I feel pain"))
        self.assertTrue(is_medical_question("I have an earache"))
        self.assertEqual(classify_medical("المريض عمل حادث"), "emergency")


class TestTokenizerMatchesRegexVersion(unittest.TestCase):
    def test_arabic_english_mixed_and_apostrophe(self):
        cases = {
            "عايز أحجز تنظيف بكرة": ["عايز", "احجز", "تنظيف", "بكره"],
            "don't want to book": ["don't", "want", "to", "book"],
            "My tooth hurts, what should I take?": [
                "my",
                "tooth",
                "hurts",
                "what",
                "should",
                "i",
                "take",
            ],
            "تمام! أيوه، احجز.": ["تمام", "ايوه", "احجز"],
            "الفينير بياخد جلستين؟": ["الفينير", "بياخد", "جلستين"],
            "مش عايز أحجز": ["مش", "عايز", "احجز"],
            "لا مش عايز": ["لا", "مش", "عايز"],
            "book_2 cleanings": ["book_2", "cleanings"],
            "a_b c'd e''f": ["a_b", "c'd", "e''f"],
            "": [],
            None: [],
        }
        for text, want in cases.items():
            self.assertEqual(_tokens(text), want, repr(text))

    def test_arabizi(self):
        # Arabizi (Latin-script Arabic) tokenizes like English words.
        self.assertEqual(_tokens("3ayez a7gez bokra"), ["3ayez", "a7gez", "bokra"])
        self.assertEqual(_tokens("ana 3ayez a7gez"), ["ana", "3ayez", "a7gez"])

    def test_hala_is_one_token_not_la(self):
        self.assertEqual(_tokens("هلا"), ["هلا"])


class TestFoldCollapsesRuns(unittest.TestCase):
    def test_three_plus_runs_collapse_to_one(self):
        self.assertEqual(_fold_arabic("تنظيييف"), "تنظيف")
        self.assertEqual(_fold_arabic("بكرةةةة"), "بكره")
        self.assertEqual(_fold_arabic("soooo"), "so")
        self.assertEqual(_fold_arabic("aaabbb"), "ab")
        self.assertEqual(
            _fold_arabic("ابييي احجززز تنظيييف بكرةةةة"), "ابي احجز تنظيف بكره"
        )

    def test_doubles_stay_doubles(self):
        self.assertEqual(_fold_arabic("book"), "book")
        # "اللّه": the shadda is a diacritic and is stripped by the
        # fold; the doubled ل stays doubled (not collapsed to one).
        self.assertEqual(_fold_arabic("اللّه"), "الله")
        self.assertEqual(_fold_arabic("ممتاز"), "ممتاز")
        self.assertEqual(_fold_arabic("aabbaa"), "aabbaa")

    def test_newlines_count_as_run_characters(self):
        # The old pattern ran with DOTALL, so a run of newlines folded too.
        self.assertEqual(_fold_arabic("a\n\n\nb"), "a\nb")
        self.assertEqual(_fold_arabic("a\n\nb"), "a\n\nb")

    def test_punctuation_runs_collapse(self):
        self.assertEqual(_fold_arabic("!!!"), "!")
        self.assertEqual(_fold_arabic(""), "")


class TestPrefetchWordSplitAndIsoDate(unittest.TestCase):
    def test_words_strips_punctuation(self):
        self.assertEqual(_words("بكام الفينير؟"), ["بكام", "الفينير"])
        self.assertEqual(_words("hello, world! 123"), ["hello", "world", "123"])
        self.assertEqual(_words("a_b-c d'e"), ["a", "b", "c", "d", "e"])
        self.assertEqual(_words(""), [])
        # Arabic-Indic digits are not in the kept ranges.
        self.assertEqual(_words("١٢٣"), [])

    def test_parse_day_iso_dates(self):
        now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
        self.assertEqual(parse_day("احجز 2026-12-10", now=now), "2026-12-10")
        self.assertEqual(parse_day("2026-12-10", now=now), "2026-12-10")
        self.assertEqual(parse_day("احجز 2026-12-10.", now=now), "2026-12-10")
        self.assertEqual(
            parse_day("احجز 2027-01-05 و 2026-12-10", now=now), "2027-01-05"
        )

    def test_parse_day_rejects_invalid_or_glued_dates(self):
        now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
        # Shape matches but not a real date -> None, no weekday fallback.
        self.assertIsNone(parse_day("احجز 2026-13-45", now=now))
        self.assertIsNone(parse_day("احجز 2026-02-30", now=now))
        # No word boundary on one side -> no match.
        self.assertIsNone(parse_day("x2026-12-10", now=now))
        self.assertIsNone(parse_day("2026-12-10x", now=now))
        self.assertIsNone(parse_day("12026-12-07", now=now))
        # Wrong shape, and Arabic-Indic digits (old regex matched the
        # shape, then fromisoformat failed -> None).
        self.assertIsNone(parse_day("2026-1-5", now=now))
        self.assertIsNone(parse_day("احجز ٢٠٢٦-١٢-١٠", now=now))


class TestNoRegexInRewrittenModules(unittest.TestCase):
    def test_no_regex_module_use_in_the_four_files(self):
        backend = Path(__file__).resolve().parent.parent
        files = (
            "app/modules/ai/agents/clinic/medical.py",
            "app/modules/ai/agents/clinic/booking_flow.py",
            "app/modules/ai/agents/clinic/prefetch.py",
            "app/modules/ai/agents/clinic/tools/_shared.py",
        )
        banned = (
            "import re",
            "re.compile",
            "re.sub",
            "re.findall",
            "re.search",
            "re.escape",
            "re.match",
            "re.UNICODE",
            "re.DOTALL",
        )
        for rel in files:
            src = (backend / rel).read_text(encoding="utf-8")
            for token in banned:
                self.assertNotIn(token, src, f"{rel}: still uses {token}")


if __name__ == "__main__":
    unittest.main()
