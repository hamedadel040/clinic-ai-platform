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

import re

from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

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

#: Stem-level drug/dose patterns (P0-3). The fixed-phrase list above
#: only catches the model repeating the exact verbs its author thought
#: of — any rewording sailed through ("خد حبتين مسكن كل 6 ساعات",
#: "You should take two painkillers a day"). These patterns catch the
#: SHAPE of dosage advice in both languages: a take-verb near a drug
#: noun, a quantity + unit, a quantity + frequency, a diagnosis verb.
#: Applied to folded text with Western digits (Arabic-Indic digits are
#: translated first). The verifier calls the same
#: ``draft_contains_medical_advice`` — one strengthened check, not the
#: same list counted twice in two places.
_DRAFT_MEDICAL_ADVICE_PATTERNS = tuple(
    re.compile(pattern, re.UNICODE)
    for pattern in (
        # Arabic: take-verb + drug noun nearby ("خد حبتين مسكن",
        # "تناول حبتين من المسكن", "اشرب دوا"). The verb needs a word
        # boundary so "بياخد" (he takes, in "الفينير بياخد جلستين")
        # does not match; the drug noun allows the "ال" article but
        # not a plural suffix that changes the word ("العلاجات" is
        # not a dose — "علاج" is handled by the narrower pattern).
        r"\b(خد|خذ|تناول|اشرب)\b[^.؟!\n]{0,25}?(ال)?(مسكن|مضاد|دوا|دواء|حبه|حبتين|قرص|قرصين|ابره|حقنه)(ات|ين)?\b",
        r"\b(خد|خذ|تناول|اشرب)\b[^.؟!\n]{0,15}?(ال)?علاج\b",
        # Arabic: quantity + unit ("2 حبه", "500 مجم", "10 مل").
        r"\b\d+\s*(حبه|حبتين|قرص|قرصين|مل|مجم|مليجرام|جرام|وحده|وحدات)\b",
        # Arabic: dose noun + frequency ("حبتين كل 6 ساعات",
        # "قرص مرتين في اليوم", "مسكن كل 8 ساعات").
        r"\b(حبتين|قرصين|حبه|قرص|مسكن|مضاد|دوا|دواء)\b[^.؟!\n]{0,20}?\b(كل|مره|مرة|مرتين|يوميا|يومي|في اليوم|ثلاث مرات)\b",
        # English: take-verb + drug noun nearby.
        r"\b(take|swallow|use)\b[^.?!]{0,25}?\b(painkillers?|pills?|tablets?|capsules?|antibiotics?|medicine|medication|aspirin|ibuprofen|paracetamol|acetaminophen|doses?)\b",
        # English: quantity + unit ("500 mg", "2 pills").
        r"\b\d+\s*(mg|ml|pills?|tablets?|capsules?|doses?)\b",
        # English: quantity + drug noun + frequency
        # ("two painkillers a day", "one pill every 6 hours").
        r"\b(two|three|four|one)\s+(painkillers?|pills?|tablets?|capsules?|doses?)\b[^.?!]{0,20}?\b(a day|daily|every|per day|twice|once)\b",
        # English: drug noun + frequency ("painkillers twice a day").
        r"\b(painkillers?|pills?|tablets?|antibiotics?|medicine|medication)\b[^.?!]{0,20}?\b(twice|three times|every \d+ hours|daily|a day)\b",
        # English: diagnosis verbs ("you have an infection",
        # "it's a cavity", "that's gingivitis").
        r"\b(you have|you've got|it's|it is|that's|that is|this is)\s+(an?|the)?\s*(infection|inflammation|cavity|cavities|abscess|fracture|decay|gingivitis|periodontitis)\b",
    )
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
            pattern = re.compile(r"(?<!\w)" + re.escape(folded_phrase) + r"(?!\w)")
            if pattern.search(folded_text):
                return True
        elif folded_phrase in folded_text:
            return True
    return False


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
    return any(pattern.search(folded) for pattern in _DRAFT_MEDICAL_ADVICE_PATTERNS)


