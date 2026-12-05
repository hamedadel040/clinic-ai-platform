"""Medical gate for STAFF questions — a thin wrapper over the patient
agent's ``classify_medical()`` (import only; that file is not modified).

Why a wrapper at all: the patient agent's gate matches the emergency
word "حادث" (accident) as a substring, and "حادث" sits inside
"محادثة" (conversation) — the core word of every inbox question
("كم محادثة مفتوحة عندنا؟"). Applied raw to staff text, the gate
refuses the whole inbox category as an emergency. The wrapper
neutralizes exactly that one inbox-vocabulary word ("محادثة" /
"محادثات", ة/ه spellings) before delegating, so:

* "كم محادثة مفتوحة عندنا؟" -> None (an inbox question, not an accident)
* "المريض عمل حادث" -> "emergency" (still gates — no "محادثة" there)
* "حصل حادث في المحادثة" -> "emergency" (the "حادث" survives the
  replacement, so a real accident report still gates)

The tiers keep the endpoint contract: "emergency" / "medical" ->
``medical_refusal``; "possibly_clinical" proceeds (service
information is legitimate clinic data, not medical advice).
"""

from __future__ import annotations

from app.modules.ai.agents.clinic.medical import classify_medical

#: Inbox vocabulary that contains the emergency stem "حادث" as a
#: substring. Replaced with a neutral word before the gate runs.
_NEUTRALIZE = ("محادثات", "محادثة", "محادثه")


def classify_staff_medical(text: str | None) -> str | None:
    """``classify_medical`` for staff questions (see module docstring)."""
    cleaned = text or ""
    for word in _NEUTRALIZE:
        cleaned = cleaned.replace(word, "رسالة")
    return classify_medical(cleaned)
