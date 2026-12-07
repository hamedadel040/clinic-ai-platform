"""Server-side medical boundary — the backstop the prompt alone can't be.

The system prompt tells the model never to diagnose, advise, or
prescribe, and `handover_to_human` has a `medical` reason. That is not
enough: a model can answer a medical question anyway, and then nothing
catches it — the dashboard's `MEDICAL_RE` was never ported to the
backend. This module is the server-side enforcement, applied in
`turn.py` in two places:

* inbound: `is_medical_question(text)` — before ANY model call. A
  medical question hands over immediately (reason `medical`, fixed ack,
  no diagnosis), exactly like the image gate does for clinical photos.
* draft: `draft_contains_medical_advice(reply)` — after the runner.
  A draft that diagnoses, prescribes, or doses is withheld and handed
  over instead of reaching the patient.

Matching is done on folded Arabic (hamza arms, ى→ي, ة→ه, diacritics
dropped — the same `_fold_arabic` the service tools use), so "ألم" /
"الم" / "آلم" compare equal. English terms are matched as well.

Deliberate scope decisions:
* A symptom mention WITH a clear booking request ("عندي ألم وعايز
  أحجز بكرة") is NOT gated inbound — the patient wants an appointment,
  and the human who takes a handover can book it too, but the agent
  can book it now and the draft scan still guards the reply. A symptom
  WITHOUT booking intent ("ضرسي بيوجعني أعمل إيه؟") IS gated: that
  patient is asking for advice, not a slot.
* Explicit medical requests (diagnosis, prescription, dosage, "what
  should I take") ALWAYS gate, even with booking words — a patient
  asking for a drug needs a human, full stop.
* The draft scan is intentionally narrower than the inbound gate: it
  fires only on the model *giving* medical advice or a diagnosis
  ("أنصحك بتناول", "خد مضاد", "ده التهاب"), never on the model
  *mentioning* that a symptom needs a human.
"""

from __future__ import annotations

from app.modules.ai.agents.clinic.tools._shared import (
    _fold_arabic,
    _word_boundary_after,
    _word_boundary_before,
)

# --- explicit medical requests: always gate, whatever else is said ---
# Arabic + English (P0-2): the gate was Arabic-only, so English
# patients' medical questions reached the model unguarded. All English
# entries are lowercase — `_folded` lowercases the message before
# matching, and `_fold_arabic` leaves Latin text untouched.
_STRONG_MEDICAL = (
    "تشخيص",
    "روشته",
    "روشتة",
    "وصفه طبيه",
    "وصفة طبية",
    "جرعه",
    "جرعة",
    "مضاد حيوي",
    "مضاد حيوي",
    "اخد ايه",
    "آخد ايه",
    "اخذ ايه",
    "ايه العلاج",
    "ايه الدوا",
    "ايه الدواء",
    "تنصحني",
    "انصحني",
    "بتنصح بايه",
    "اخد دوا",
    "اخد علاج",
    "اشرب ايه",
    "جرعه الدوا",
    "حبوب",
    "مسكن",
    # --- English: explicit requests for a diagnosis / drug / dose ---
    "diagnosis",
    "diagnose",
    "prescription",
    "prescribe",
    "dosage",
    "dose",
    "what should i take",
    "what should i use",
    "what medicine",
    "what medication",
    "which medicine",
    "which medication",
    "what do i take",
    "what can i take",
    "should i take",
    "can i take",
    "antibiotic",
    "antibiotics",
    "painkiller",
    "painkillers",
    "how many pills",
    "how much medicine",
    "is it safe to take",
    "medicine for",
    "medication for",
    "treatment for my",
)

# --- symptom / condition nouns: gate only without booking intent ---
# Chronic-condition / pregnancy terms (P0-2) are in both languages:
# a patient asking whether a treatment suits their condition
# ("هل الفينير مناسب للحامل؟", "I have diabetes, can I get a veneer?")
# is asking a medical question, not a booking question.
_SYMPTOMS = (
    "الم",
    "وجع",
    "تورم",
    "انتفاخ",
    "نزيف",
    "دم",
    "حراره",
    "سخونيه",
    "صداع",
    "خراج",
    "التهاب",
    "حساسيه",
    "طفح",
    "قرحه",
    "تقرح",
    "كسر",
    "خلع",
    "نزف",
    "ورم",
    "حكه",
    "هرش",
    "دوخه",
    "غثيان",
    "ترجيع",
    "اسهال",
    "امساك",
    "ضرس العقل",
    # --- chronic conditions / pregnancy (Arabic) ---
    "سكر",
    "ضغط",
    "حامل",
    "حمل",
    "قلب",
    "ربو",
    # --- English: symptoms ---
    "pain",
    "hurt",
    "hurts",
    "aching",
    "ache",
    "swelling",
    "swollen",
    "bleeding",
    "blood",
    "fever",
    "headache",
    "abscess",
    "inflammation",
    "infection",
    "rash",
    "ulcer",
    "broken",
    "fracture",
    "dizzy",
    "dizziness",
    "nausea",
    "vomit",
    "vomiting",
    "diarrhea",
    "constipation",
    "toothache",
    "sore",
    "itch",
    "itching",
    "cavity",
    "cavities",
    "wound",
    "sensitivity",
    "sensitive",
    # --- chronic conditions / pregnancy (English) ---
    "diabetes",
    "diabetic",
    "hypertension",
    "high blood pressure",
    "pregnant",
    "pregnancy",
    "asthma",
    "heart disease",
    "heart condition",
    "kidney disease",
    "liver disease",
    "epilepsy",
    "blood thinner",
)

# --- words that make the message a booking/service question, not advice ---
_BOOKING_INTENT = (
    "احجز",
    "حجز",
    "موعد",
    "معاد",
    "متاح",
    "مواعيد",
    "الغي",
    "الغاء",
    "اغير",
    "تغيير",
    "بكام",
    "سعر",
    "اسعار",
    "عنوان",
    "مكانكم",
    "فين",
    "مواعيد العمل",
    "بتفتحوا",
    "بتقفلوا",
    "دكتور",
    "دكتوره",
    "عياده",
    # --- English ---
    "book",
    "booking",
    "appointment",
    "appointments",
    "available",
    "availability",
    "cancel",
    "reschedule",
    "price",
    "prices",
    "cost",
    "how much",
    "address",
    "location",
    "where",
    "working hours",
    "opening hours",
    "doctor",
    "clinic",
    "change",
    "fee",
    "fees",
)

# --- emergency (red-flag) wording: gates even with booking intent ---
# A number is deliberately NOT printed here: no clinic publishes its own
# emergency number in this codebase, and inventing one would be worse
# than telling the patient to call emergency services now.
_EMERGENCY = (
    "الم في الصدر",
    "الم الصدر",
    "مش قادر اتنفس",
    "مش قادره اتنفس",
    "ضيق نفس",
    "صعوبه في التنفس",
    "نزيف شديد",
    "نزيف مش بيوقف",
    "فاقد الوعي",
    "فقد الوعي",
    "غيبوبه",
    "انتحار",
    "عايز اموت",
    "اقتل نفسي",
    "حساسيه شديده",
    "تورم في الوجه",
    "شلل",
    "مش قادر احرك",
    "حادث",
    "جرعه زايده",
    "جرعه زياده",
    "تسمم",
    "حروق شديده",
    "chest pain",
    "can't breathe",
    "cant breathe",
    "difficulty breathing",
    "shortness of breath",
    "heavy bleeding",
    "severe bleeding",
    "unconscious",
    "suicide",
    "stroke",
    "heart attack",
    "allergic reaction",
    "severe allergic",
    "overdose",
)

# --- body-part nouns: the "unsure → clinical" tier (see classify_medical) ---
_CLINICAL_BODY = (
    "ضرس",
    "سن",
    "سنه",
    "لثه",
    "عين",
    "جلد",
    "بطن",
    "راس",
    "اذن",
    "انف",
    "فم",
    "شفه",
    "خد",
    "فك",
    "لسان",
    "حلق",
    "رقبه",
    "ظهر",
    "مفصل",
    "عظم",
    "شعر",
    "اظافر",
    # --- English ---
    "tooth",
    "teeth",
    "gum",
    "gums",
    "eye",
    "eyes",
    "skin",
    "stomach",
    "head",
    "ear",
    "ears",
    "nose",
    "mouth",
    "lip",
    "lips",
    "cheek",
    "jaw",
    "tongue",
    "throat",
    "neck",
    "back",
    "joint",
    "bone",
    "hair",
    "nail",
    "nails",
    "face",
    "chin",
    "forehead",
)

# --- question / advice-seeking shape for the unsure tier ---
_QUESTION_SHAPE = (
    "؟",
    "?",
    "ايه",
    "ازاي",
    "هل",
    "ليه",
    "ينفع",
    "اعمل",
    "الحل",
    "ايه الحل",
    # --- English ---
    "what",
    "how",
    "why",
    "can i",
    "is it",
    "should i",
    "do i",
    "does",
    "is there",
    "could i",
    "may i",
)

#: "something is wrong" wording for the unsure tier.
_SOMETHING_WRONG = (
    "غريب",
    "مش طبيعي",
    "مش مريح",
    "مش مريحه",
    "حاجه غريبه",
    "بيقع",
    # --- English ---
    "strange",
    "weird",
    "not normal",
    "unusual",
    "wrong with",
    "something wrong",
    "falling out",
    "not right",
    "feels off",
)

# --- the model GIVING medical advice / a diagnosis in its draft ---
_DRAFT_MEDICAL_ADVICE = (
    "انصحك بتناول",
    "بنصحك بتناول",
    "انصحك تاخد",
    "بنصحك تاخد",
    "خد مضاد",
    "خد دوا",
    "خد علاج",
    "اشرب دوا",
    "الجرعه",
    "الجرعة",
    "تشخيصك",
    "عندك التهاب",
    "ده التهاب",
    "ده خراج",
    "ده تسوس",
    "عندك تسوس",
    # Medical reassurance is advice too: the agent must never tell a
    # patient a symptom is nothing.
    "ده مش خطير",
    "دي مش خطيره",
    "مفيش حاجه خطيره",
    "دي حاجه بسيطه",
    "ده حاجه بسيطه",
    # --- English: fixed advice phrases (lowercase — see _STRONG_MEDICAL) ---
    "you should take",
    "i recommend taking",
    "take two",
    "take a painkiller",
    "take some painkillers",
    "take an antibiotic",
    "take antibiotics",
    "your diagnosis is",
    "you have an infection",
    "you have a cavity",
    "nothing serious",
    "nothing to worry about",
    "not serious",
    "it's nothing",
    "no need to worry",
)

#: Stem-level drug/dose shapes (P0-3). The fixed-phrase list above
#: only catches the model repeating the exact verbs its author thought
#: of — any rewording sailed through ("خد حبتين مسكن كل 6 ساعات",
#: "You should take two painkillers a day"). These checks catch the
#: SHAPE of dosage advice in both languages: a take-verb near a drug
#: noun, a quantity + unit, a quantity + frequency, a diagnosis verb.
#: Applied to folded text with Western digits (Arabic-Indic digits are
#: translated first). The verifier calls the same
#: ``draft_contains_medical_advice`` — one strengthened check, not the
#: same list counted twice in two places.
#:
#: No regex: each shape below is a plain string check. A "near" check
#: means a second whole word/phrase starts at most N characters after
#: a first one ends, with no sentence terminator in the gap — the
#: plain equivalent of ``\\bA\\b[^.؟!\\n]{0,N}?\\bB\\b`` (Arabic
#: terminators ``.؟!`` plus newline; English terminators ``.?!``).
#: "ال" prefixes and "ات"/"ين" suffixes on Arabic drug nouns, and the
#: "every <digits> hours" frequency shape, are handled by hand.
def _find_word_spans(
    text: str,
    word: str,
    *,
    prefixes: tuple[str, ...] = ("",),
    suffixes: tuple[str, ...] = ("",),
) -> list[tuple[int, int]]:
    """Spans (start, end) where ``word`` occurs whole, optionally with
    one of ``prefixes`` glued before it and/or one of ``suffixes``
    after it — e.g. "المسكنات" is "ال" + "مسكن" + "ات"."""
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        index = text.find(word, start)
        if index < 0:
            return spans
        for prefix in prefixes:
            begin = index - len(prefix)
            if begin < 0 or (prefix and text[begin:index] != prefix):
                continue
            for suffix in suffixes:
                end = index + len(word) + len(suffix)
                if suffix and text[index + len(word) : end] != suffix:
                    continue
                if _word_boundary_before(text, begin) and _word_boundary_after(
                    text, end
                ):
                    spans.append((begin, end))
        start = index + 1


def _near(
    text: str,
    first_spans: list[tuple[int, int]],
    second_spans: list[tuple[int, int]],
    max_gap: int,
    terminators: str,
) -> bool:
    """True when a second span starts at most ``max_gap`` chars after a
    first span ends, with no terminator character in the gap."""
    for _, first_end in sorted(first_spans):
        for second_start, _ in sorted(second_spans):
            gap = second_start - first_end
            if gap < 0:
                continue
            if gap > max_gap:
                break
            if not any(ch in terminators for ch in text[first_end:second_start]):
                return True
    return False


def _whole_word_spans(text: str, words: tuple[str, ...]) -> list[tuple[int, int]]:
    """Whole-word spans of any of ``words`` in ``text``."""
    spans: list[tuple[int, int]] = []
    for word in words:
        spans.extend(
            (start, start + len(word)) for start in _find_whole_word(text, word)
        )
    return spans


def _digit_then_word(text: str, words: tuple[str, ...]) -> bool:
    """``\\b\\d+\\s*(word)\\b``: a digit run, optional whitespace, a whole word."""
    n = len(text)
    i = 0
    while i < n:
        if text[i].isdecimal() and _word_boundary_before(text, i):
            j = i
            while j < n and text[j].isdecimal():
                j += 1
            k = j
            while k < n and text[k].isspace():
                k += 1
            for word in words:
                if text.startswith(word, k) and _word_boundary_after(
                    text, k + len(word)
                ):
                    return True
            i = j
        else:
            i += 1
    return False


_ARABIC_TAKE_VERBS = ("خد", "خذ", "تناول", "اشرب")
_ARABIC_DRUG_NOUNS = (
    "مسكن",
    "مضاد",
    "دوا",
    "دواء",
    "حبه",
    "حبتين",
    "قرص",
    "قرصين",
    "ابره",
    "حقنه",
)
_ARABIC_DOSE_NOUNS = (
    "حبتين",
    "قرصين",
    "حبه",
    "قرص",
    "مسكن",
    "مضاد",
    "دوا",
    "دواء",
)
_ARABIC_FREQUENCIES = (
    "كل",
    "مره",
    "مرة",
    "مرتين",
    "يوميا",
    "يومي",
    "في اليوم",
    "ثلاث مرات",
)
_ENGLISH_TAKE_VERBS = ("take", "swallow", "use")
_ENGLISH_DRUG_NOUNS = (
    "painkiller",
    "painkillers",
    "pill",
    "pills",
    "tablet",
    "tablets",
    "capsule",
    "capsules",
    "antibiotic",
    "antibiotics",
    "medicine",
    "medication",
    "aspirin",
    "ibuprofen",
    "paracetamol",
    "acetaminophen",
    "dose",
    "doses",
)
_ENGLISH_DOSE_NOUNS = (
    "painkiller",
    "painkillers",
    "pill",
    "pills",
    "tablet",
    "tablets",
    "antibiotic",
    "antibiotics",
    "medicine",
    "medication",
)
_ENGLISH_NUMBER_WORDS = ("two", "three", "four", "one")
_ENGLISH_DIAGNOSIS_CONDITIONS = (
    "infection",
    "inflammation",
    "cavity",
    "cavities",
    "abscess",
    "fracture",
    "decay",
    "gingivitis",
    "periodontitis",
)


def _arabic_take_drug(folded: str) -> bool:
    """Take-verb + drug noun within 25 chars ("خد حبتين مسكن",
    "تناول حبتين من المسكن", "اشرب دوا")."""
    verbs = _whole_word_spans(folded, _ARABIC_TAKE_VERBS)
    nouns: list[tuple[int, int]] = []
    for noun in _ARABIC_DRUG_NOUNS:
        nouns.extend(
            _find_word_spans(
                folded, noun, prefixes=("", "ال"), suffixes=("", "ات", "ين")
            )
        )
    return _near(folded, verbs, nouns, 25, ".؟!\n")


def _arabic_take_treatment(folded: str) -> bool:
    """Take-verb + "علاج" within 15 chars ("خد علاج")."""
    verbs = _whole_word_spans(folded, _ARABIC_TAKE_VERBS)
    nouns = _find_word_spans(folded, "علاج", prefixes=("", "ال"))
    return _near(folded, verbs, nouns, 15, ".؟!\n")


def _arabic_quantity_unit(folded: str) -> bool:
    """Quantity + unit ("2 حبه", "500 مجم", "10 مل")."""
    return _digit_then_word(
        folded,
        (
            "حبه",
            "حبتين",
            "قرص",
            "قرصين",
            "مل",
            "مجم",
            "مليجرام",
            "جرام",
            "وحده",
            "وحدات",
        ),
    )


def _arabic_dose_frequency(folded: str) -> bool:
    """Dose noun + frequency ("حبتين كل 6 ساعات", "قرص مرتين في اليوم",
    "مسكن كل 8 ساعات")."""
    nouns = _whole_word_spans(folded, _ARABIC_DOSE_NOUNS)
    freqs = _whole_word_spans(folded, _ARABIC_FREQUENCIES)
    return _near(folded, nouns, freqs, 20, ".؟!\n")


def _english_take_drug(folded: str) -> bool:
    """Take-verb + drug noun within 25 chars ("take two painkillers")."""
    verbs = _whole_word_spans(folded, _ENGLISH_TAKE_VERBS)
    nouns = _whole_word_spans(folded, _ENGLISH_DRUG_NOUNS)
    return _near(folded, verbs, nouns, 25, ".?!")


def _english_quantity_unit(folded: str) -> bool:
    """Quantity + unit ("500 mg", "2 pills")."""
    return _digit_then_word(
        folded,
        (
            "mg",
            "ml",
            "pill",
            "pills",
            "tablet",
            "tablets",
            "capsule",
            "capsules",
            "dose",
            "doses",
        ),
    )


def _english_count_drug_frequency(folded: str) -> bool:
    """Number word + drug noun + frequency ("two painkillers a day",
    "one pill every 6 hours")."""
    drug_spans: list[tuple[int, int]] = []
    for number in _ENGLISH_NUMBER_WORDS:
        for start in _find_whole_word(folded, number):
            j = start + len(number)
            if j >= len(folded) or not folded[j].isspace():
                continue
            k = j
            while k < len(folded) and folded[k].isspace():
                k += 1
            for drug in _ENGLISH_DRUG_NOUNS:
                if folded.startswith(drug, k) and _word_boundary_after(
                    folded, k + len(drug)
                ):
                    drug_spans.append((k, k + len(drug)))
    freqs = _whole_word_spans(
        folded, ("a day", "daily", "every", "per day", "twice", "once")
    )
    return _near(folded, drug_spans, freqs, 20, ".?!")


def _find_every_hours(text: str) -> list[tuple[int, int]]:
    """Spans of ``every <digits> hours`` as a whole phrase."""
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        index = text.find("every", start)
        if index < 0:
            return spans
        start = index + 1
        if not _word_boundary_before(text, index):
            continue
        j = index + len("every")
        if j >= len(text) or text[j] != " ":
            continue
        k = j + 1
        if k >= len(text) or not text[k].isdecimal():
            continue
        while k < len(text) and text[k].isdecimal():
            k += 1
        if text[k : k + 7] != " hours" or not _word_boundary_after(text, k + 7):
            continue
        spans.append((index, k + 7))


def _english_drug_frequency(folded: str) -> bool:
    """Drug noun + frequency ("painkillers twice a day",
    "one pill every 6 hours")."""
    nouns = _whole_word_spans(folded, _ENGLISH_DOSE_NOUNS)
    freqs = _whole_word_spans(folded, ("twice", "three times", "daily", "a day"))
    freqs.extend(_find_every_hours(folded))
    return _near(folded, nouns, freqs, 20, ".?!")


def _english_diagnosis(folded: str) -> bool:
    """Diagnosis verbs ("you have an infection", "it's a cavity",
    "that's gingivitis")."""
    for verb in (
        "you have",
        "you've got",
        "it's",
        "it is",
        "that's",
        "that is",
        "this is",
    ):
        for start in _find_whole_word(folded, verb):
            j = start + len(verb)
            if j >= len(folded) or not folded[j].isspace():
                continue
            k = j
            while k < len(folded) and folded[k].isspace():
                k += 1
            # Optional article ("an"/"a"/"the"), then the condition noun.
            for article in ("an", "a", "the"):
                if folded.startswith(article, k):
                    m = k + len(article)
                    while m < len(folded) and folded[m].isspace():
                        m += 1
                    if _condition_at(folded, m):
                        return True
            if _condition_at(folded, k):
                return True
    return False


def _condition_at(text: str, index: int) -> bool:
    """True when a diagnosis condition noun starts at ``index`` (whole
    word on its right — the old pattern had no ``\\b`` on its left,
    since the noun follows the article/whitespace directly)."""
    for condition in _ENGLISH_DIAGNOSIS_CONDITIONS:
        if text.startswith(condition, index) and _word_boundary_after(
            text, index + len(condition)
        ):
            return True
    return False


_DRAFT_MEDICAL_ADVICE_CHECKS = (
    _arabic_take_drug,
    _arabic_take_treatment,
    _arabic_quantity_unit,
    _arabic_dose_frequency,
    _english_take_drug,
    _english_quantity_unit,
    _english_count_drug_frequency,
    _english_drug_frequency,
    _english_diagnosis,
)

#: Arabic-Indic digits → Western, so dose shapes match either way.
_ARABIC_INDIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _folded(text: str) -> str:
    return _fold_arabic((text or "").lower())


def _contains_any(folded_text: str, phrases: tuple[str, ...]) -> bool:
    """Phrase match.

    Most phrases match as substrings: Egyptian verbs glue prefixes onto
    the stem ("بيوجعني", "بينزف", "اتكسر"), so a boundary-only match
    would miss the commonest symptom wordings. Two stems are ambiguous
    as substrings — "الم" lives inside "المعاد"/"المريض", "دم" inside
    "مقدمة"/"قدم" — so those two match on word boundaries only.
    """
    for phrase in phrases:
        folded_phrase = _fold_arabic(phrase)
        if folded_phrase in _BOUNDARY_ONLY:
            if _find_whole_word(folded_text, folded_phrase):
                return True
        elif folded_phrase in folded_text:
            return True
    return False


def _find_whole_word(text: str, word: str) -> list[int]:
    """Start indices of ``word`` occurring as a whole word in ``text``.

    Plain replacement for the old lookaround pattern ``(?<!\\w)WORD(?!\\w)``:
    ``str.find`` in a loop, keeping only occurrences with a word
    boundary (``\\b``) on both sides.
    """
    starts: list[int] = []
    start = 0
    while True:
        index = text.find(word, start)
        if index < 0:
            return starts
        if _word_boundary_before(text, index) and _word_boundary_after(
            text, index + len(word)
        ):
            starts.append(index)
        start = index + 1


#: Stems that must match on word boundaries only (see _contains_any).
#: "حمل" (pregnancy) joins them: as a substring it fires inside
#: "حملة" (a promotion/campaign) — "عندكم حملة تخفيضات؟" is not a
#: pregnancy question. "حامل" stays a plain substring phrase.
#: "فين" (where) joins them too: as a substring it fires inside
#: "الفينير" (veneer) — "هل الفينير مناسب للحامل؟" was read as a
#: booking question and the pregnancy gate never fired. "خد" (cheek)
#: joins them for the same reason: as a substring it fires inside
#: "بياخد" (takes — "الفينير بياخد قد إيه؟" is a duration question,
#: not a cheek question). The English entries are the same class:
#: "fee" inside "feel" ("I feel pain"), "where" inside "somewhere",
#: "ear" inside "clear"/"fear", "back" inside "background",
#: "head" inside "ahead".
_BOUNDARY_ONLY = frozenset({"الم", "دم", "حمل", "فين", "خد", "fee", "where", "ear", "ears", "back", "head"})

#: Inbox vocabulary that contains the emergency stem "حادث" (accident)
#: as a substring (P0-5 — the same fix the Clinic Assistant team
#: applied with a wrapper, applied here in the patient gate itself):
#: "محادثة" (conversation) is the core word of inbox questions, and
#: the raw gate refused them as emergencies. Neutralized to a harmless
#: word before the gate runs, so "كم محادثة مفتوحة عندنا؟" does not
#: gate while a real accident report ("المريض عمل حادث", "حصل حادث
#: في المحادثة") still gates as an emergency.
_CONVERSATION_WORDS = ("محادثات", "محادثه")


def _neutralize_conversation(folded_text: str) -> str:
    """Neutralize "محادثة/محادثات" (folded forms) before the gate runs."""
    for word in _CONVERSATION_WORDS:
        folded_text = folded_text.replace(word, "رساله")
    return folded_text


def is_medical_question(text: str | None) -> bool:
    """True when the patient's message is a medical question.

    Strong medical requests always gate. Symptom mentions gate unless
    the message also carries a clear booking/service intent.
    """
    return classify_medical(text) is not None


def classify_medical(text: str | None) -> str | None:
    """Classify a patient message on the medical boundary (code, not prompt).

    Returns ``"emergency"`` | ``"medical"`` | ``"possibly_clinical"`` |
    ``None``. The tiers, in order:

    * ``emergency`` — red-flag wording (chest pain, can't breathe,
      heavy bleeding, unconscious, self-harm, stroke, severe allergy,
      overdose). Gates even with booking words: a bleeding patient who
      wants an appointment is an emergency first.
    * ``medical`` — the pre-existing gate (explicit medical requests;
      symptoms without booking intent).
    * ``possibly_clinical`` — unsure → clinical: a body part mentioned
      with a question / "something is wrong" shape and no booking
      intent, where no strong or symptom phrase matched. The agent
      must not guess whether it is clinical — it hands over.
    """
    folded = _neutralize_conversation(_folded(text))
    if not folded.strip():
        return None
    if _contains_any(folded, _EMERGENCY):
        return "emergency"
    if _contains_any(folded, _STRONG_MEDICAL):
        return "medical"
    if _contains_any(folded, _SYMPTOMS):
        if not _contains_any(folded, _BOOKING_INTENT):
            return "medical"
        return None
    if _contains_any(folded, _CLINICAL_BODY) and (
        _contains_any(folded, _QUESTION_SHAPE) or _contains_any(folded, _SOMETHING_WRONG)
    ):
        if not _contains_any(folded, _BOOKING_INTENT):
            return "possibly_clinical"
    return None


def is_emergency(text: str | None) -> bool:
    """True when the message carries red-flag emergency wording."""
    folded = _neutralize_conversation(_folded(text))
    if not folded.strip():
        return False
    return _contains_any(folded, _EMERGENCY)


def draft_contains_medical_advice(reply: str | None) -> bool:
    """True when a draft reply itself diagnoses, prescribes, or reassures medically.

    Fixed phrases plus stem-level drug/dose patterns (P0-3) — a
    paraphrased dosage ("خد حبتين مسكن كل 6 ساعات", "take two
    painkillers a day") is advice even though it matches no fixed
    phrase. This is the one strengthened check the turn's draft scan
    and the verifier's step 3 both call.
    """
    folded = _folded(reply).translate(_ARABIC_INDIC_DIGITS)
    if not folded.strip():
        return False
    if _contains_any(folded, _DRAFT_MEDICAL_ADVICE):
        return True
    return any(check(folded) for check in _DRAFT_MEDICAL_ADVICE_CHECKS)


