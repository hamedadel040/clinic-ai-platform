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
    folded = _folded(text)
    if not folded.strip():
        return False
    if _contains_any(folded, _STRONG_MEDICAL):
        return True
    if _contains_any(folded, _SYMPTOMS):
        return not _contains_any(folded, _BOOKING_INTENT)
    return False


def draft_contains_medical_advice(reply: str | None) -> bool:
    """True when a draft reply itself diagnoses, prescribes, or reassures medically."""
    folded = _folded(reply)
    if not folded.strip():
        return False
    return _contains_any(folded, _DRAFT_MEDICAL_ADVICE)


#: Fixed ack for a gated medical question — no diagnosis, no advice, no
#: medical reassurance ("don't worry, it's nothing" is forbidden by the
#: prompt for exactly this reason).
MEDICAL_QUESTION_ACK = (
    "سؤالك ده محتاج حد من الفريق يرد عليه — حوّلته للفريق وهيكملوا معاك."
)
