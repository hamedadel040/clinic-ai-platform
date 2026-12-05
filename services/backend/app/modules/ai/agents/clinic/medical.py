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
)

# --- symptom / condition nouns: gate only without booking intent ---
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
    "heavy bleeding",
    "unconscious",
    "suicide",
    "stroke",
    "allergic reaction",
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
)

# --- question / advice-seeking shape for the unsure tier ---
_QUESTION_SHAPE = (
    "؟",
    "ايه",
    "ازاي",
    "هل",
    "ليه",
    "ينفع",
    "اعمل",
    "الحل",
    "ايه الحل",
)

#: "something is wrong" wording for the unsure tier.
_SOMETHING_WRONG = (
    "غريب",
    "مش طبيعي",
    "مش مريح",
    "مش مريحه",
    "حاجه غريبه",
    "بيقع",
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
)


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
_BOUNDARY_ONLY = frozenset({"الم", "دم"})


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
    folded = _folded(text)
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
    folded = _folded(text)
    if not folded.strip():
        return False
    return _contains_any(folded, _EMERGENCY)


def draft_contains_medical_advice(reply: str | None) -> bool:
    """True when a draft reply itself diagnoses, prescribes, or reassures medically."""
    folded = _folded(reply)
    if not folded.strip():
        return False
    return _contains_any(folded, _DRAFT_MEDICAL_ADVICE)


#: Reference wording ONLY (standing rule, 2026-12-05: no canned patient
#: replies — every reply the patient sees is computed live by the model
#: under the prompt rules, and a gated/failed turn hands over with NO
#: patient message). These strings are NEVER sent; the turn returns
#: reply=None on the gate paths. Kept because the safety wording they
#: encode (no diagnosis, no advice, no medical reassurance; emergency
#: → call emergency services now) is what the PROMPT must produce, and
#: the design test pins that wording here rather than in a live reply.
#: Do NOT re-wire them into a reply path.
MEDICAL_QUESTION_ACK = (
    "سؤالك ده محتاج حد من الفريق يرد عليه — حوّلته للفريق وهيكملوا معاك."
)

#: Reference wording for a red-flag emergency — no triage, no
#: reassurance, no appointment offer. (Never sent; see above. The
#: emergency turn runs the model under the prompt rules, which produce
#: this wording live, and forces handover reason emergency.)
EMERGENCY_ACK = (
    "دي حالة طارئة — اتصل بالإسعاف فورًا، وحوّلت رسالتك للفريق عشان "
    "يتابعوا معاك دلوقتي."
)

#: Reference wording for a handover recorded outside working hours.
#: (Never sent; see above.)
OUTSIDE_HOURS_HANDOVER_ACK = (
    "الفريق مش متاح دلوقتي، بس سجّلت رسالتك وحوّلتها ليهم — هيكلموك "
    "في أول وقت شغل."
)
