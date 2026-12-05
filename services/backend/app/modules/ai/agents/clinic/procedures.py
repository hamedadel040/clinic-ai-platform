"""Procedures per job (P2-6, Fin-style prompt architecture).

One Procedure per job — trigger (when it starts AND when it must
not), steps, tools it may call, what to ask, and how it ends
(resolve / handover) — replaces the single mega-prompt incrementally,
starting with book / cancel / reschedule. The base system prompt
still carries the rules; a Procedure is the job-specific section the
runner appends when the turn's intent matches, so the model gets the
steps for THIS job instead of every job at once.
"""

from __future__ import annotations

PROCEDURES: dict[str, dict] = {
    "book": {
        "trigger": "The patient asks to book an appointment (or confirms a proposed one). Must NOT start when the patient only asks a price/hours question.",
        "steps": [
            "Collect the missing slots first: service, day, time, patient name (ask one question at a time).",
            "Call get_free_slots for the day (booking_intent=true) — never invent a time.",
            "Call propose_change kind=book with the free slot — this only creates a draft.",
            "Show the proposal (service, doctor, date, time, price) and ask the patient to confirm.",
            "Never say the booking is confirmed until the system confirms it.",
        ],
        "tools": ["lookup_service", "get_free_slots", "propose_change"],
        "end": "resolve when the patient confirms and the system commits; handover when the slot is taken and no alternative works.",
    },
    "cancel": {
        "trigger": "The patient asks to cancel an appointment. Must NOT start on a vague complaint about a booking.",
        "steps": [
            "Call get_my_appointments to find the appointment (never ask for an appointment number).",
            "If there is more than one, ask which one — never guess.",
            "Call propose_change kind=cancel — this only creates a draft.",
            "Show which appointment will be cancelled and ask the patient to confirm.",
        ],
        "tools": ["get_my_appointments", "propose_change"],
        "end": "resolve when the patient confirms and the system cancels; handover when identity cannot be verified.",
    },
    "reschedule": {
        "trigger": "The patient asks to move an appointment to another day/time.",
        "steps": [
            "Call get_my_appointments to find the appointment in focus.",
            "Call get_free_slots for the new day (booking_intent=true).",
            "Call propose_change kind=reschedule with starts_at = the NEW slot.",
            "Show the old and new times and ask the patient to confirm.",
        ],
        "tools": ["get_my_appointments", "get_free_slots", "propose_change"],
        "end": "resolve when the patient confirms and the system moves it; handover when the new slot is taken and no alternative works.",
    },
    "price_question": {
        "trigger": "The patient asks a price (or details) about a service, with no booking words.",
        "steps": [
            "Call lookup_service with the service name/symptom words.",
            "Quote ONLY the price the tool returned, for the service it returned.",
            "Do not call get_free_slots — a price question needs no slots.",
        ],
        "tools": ["lookup_service"],
        "end": "resolve with the quoted price; handover when the service does not exist after two searches.",
    },
}


def procedure_text(job: str, *, language: str = "ar") -> str | None:
    """The Procedure for ``job`` as prompt text, or None."""
    proc = PROCEDURES.get(job)
    if proc is None:
        return None
    steps = "\n".join(f"- {step}" for step in proc["steps"])
    header = "الإجراء لهذه المهمة:" if language != "en" else "Procedure for this job:"
    return (
        f"{header}\n"
        f"يبدأ عندما: {proc['trigger']}\n"
        f"الخطوات:\n{steps}\n"
        f"الأدوات المسموحة: {', '.join(proc['tools'])}\n"
        f"ينتهي: {proc['end']}"
    )


def detect_job(user_message: str) -> str | None:
    """Best-guess job for a patient message (keyword routing, code-side)."""
    text = (user_message or "").lower()
    if any(w in text for w in ("الغي", "الغاء", "cancel", "ألغي")):
        return "cancel"
    if any(w in text for w in ("غيّر", "غير المعاد", "انقل", "reschedule", "move my appointment")):
        return "reschedule"
    if any(w in text for w in ("احجز", "حجز", "موعد", "معاد", "book")):
        return "book"
    if any(w in text for w in ("سعر", "بكام", "تكلفة", "price", "cost", "how much")):
        return "price_question"
    return None
