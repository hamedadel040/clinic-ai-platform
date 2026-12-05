"""Verifier / supervisor pass — the final gate before a reply is sent.

Report §10 item 7. The runner's draft passes through three checks
here, in code, after the grounding and medical-draft scans in
``turn.py``:

1. **Numerals match tool results** — the grounding check already
   enforces this; the verifier re-checks it with the same ledger, so a
   caller that skips grounding still cannot send an invented number.
2. **Slot still free / booking exists** — when the reply claims a
   booking is confirmed ("تم تأكيد" / "حجزك مؤكد"), a confirmed
   appointment for this phone must actually exist in the DB. A claim
   with no booking behind it is withheld, never sent.
3. **No clinical language** — the draft scan (``medical.py``) runs
   again here, so the verifier is a single gate for every reply.
4. **No PII leak** — the reply must not contain a phone-number-like
   digit run (other than the clinic's own published phones), another
   patient's name, or a UUID. The agent must never hand one patient
   another patient's details.

On failure the reply is withheld (``blocked_reason`` set, handover
``policy``) — the verifier never rewrites a reply, because a corrected
reply is a new draft that needs its own verification.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.grounding import check_grounding
from app.modules.ai.agents.clinic.ledger import facts_from_tool_calls
from app.modules.ai.agents.clinic.medical import draft_contains_medical_advice
from app.modules.ai.agents.clinic.models import Appointment, Doctor, Patient
from app.modules.ai.agents.clinic.tools._shared import as_utc_aware

#: A phone-number-like run: 9+ digits (allowing spaces/dashes), but
#: not a year (4 digits) or a price (short). Arabic-Indic digits count
#: too — they are folded to Western digits before matching.
_PHONE_RUN = re.compile(r"[0-9٠-٩][0-9٠-٩\s\-]{7,}[0-9٠-٩]")

#: A UUID anywhere in a patient-facing reply is a leak (or a bug).
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

#: Wording that claims a booking is confirmed.
_CONFIRMATION_CLAIMS = (
    "تم تأكيد",
    "تم تاكيد",
    "حجزك مؤكد",
    "حجزك مؤكّد",
    "معادك مؤكد",
    "تم حجز",
    "تم الحجز",
)

#: Wording that claims an appointment was cancelled.
_CANCELLATION_CLAIMS = (
    "تم إلغاء",
    "تم الغاء",
    "تم الإلغاء",
    "معادك اتلغى",
    "تم الغاء معادك",
)

#: Wording that claims an appointment was moved.
_RESCHEDULE_CLAIMS = (
    "تم تغيير",
    "تم التغيير",
    "معادك اتغير",
)

#: Required safety content of a model-generated handover reply, per kind
#: (standing rule: no canned patient replies — the model writes the
#: reply, the verifier checks it carries the required content).
#: Each kind maps to groups of markers; the reply must contain at least
#: one marker from EVERY group. Markers are plain substrings on a
#: casefolded reply: "سعاف" covers إسعاف/الإسعاف/اسعاف, "طوار" covers
#: طوارئ/طواري, "وصل" covers وصلت/وصلتني, "فريق" covers الفريق/فريق العمل.
_HANDOVER_REPLY_MARKERS = {
    # Emergency: must tell the patient to call emergency services.
    "emergency": (("سعاف", "طوار", "emergency", "ambulance"),),
    # Medical question: must say the team will follow up.
    "medical": (("فريق", "team", "staff"),),
    # Sensitive image (payment proof / complaint): must acknowledge
    # receipt and say the team will follow up — never confirm money details.
    "sensitive_image": (
        ("وصل", "received"),
        ("فريق", "team", "staff"),
    ),
    # Clinical photo: same — receipt + team follow-up, never a diagnosis.
    "clinical_photo": (
        ("وصل", "received"),
        ("فريق", "team", "staff"),
    ),
}


def handover_reply_ok(kind: str, reply: str | None) -> bool:
    """True when a model-generated handover reply carries the required
    safety content for its kind — and no medical advice.

    Unknown kind fails closed. This is the check the handover gates run
    on the model's draft before sending it; a reply that misses the
    required content is retried once, then the turn hands over with no
    patient reply rather than a canned line.
    """
    if not reply or not reply.strip():
        return False
    if draft_contains_medical_advice(reply):
        return False
    groups = _HANDOVER_REPLY_MARKERS.get(kind)
    if groups is None:
        return False
    folded = reply.casefold()
    return all(any(marker in folded for marker in group) for group in groups)


_ARABIC_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _digits(text: str) -> str:
    return (text or "").translate(_ARABIC_INDIC)


async def verify_reply(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    patient_phone: str,
    reply: str,
    tool_calls_made: list | None = None,
    patient_messages: list | None = None,
    clinic_phones: list[str] | None = None,
) -> str | None:
    """Verify a draft reply. Returns a failure reason, or None when it passes.

    ``tool_calls_made`` are the runner's tool records (the grounding
    ledger is rebuilt from them); ``patient_messages`` are the
    patient-echoed numerals the reply may repeat.
    """
    if not reply:
        return "empty_reply"
    # 1. Numerals must trace to a tool fact (or a patient echo).
    facts = facts_from_tool_calls(tool_calls_made or [])
    if facts:
        reason = check_grounding(reply, facts, patient_messages or [])
        if reason is not None:
            return f"grounding:{reason}"
    # 2. A confirmation claim needs a confirmed booking behind it.
    if any(claim in reply for claim in _CONFIRMATION_CLAIMS):
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        rows = (
            await session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == tenant_id,
                    Appointment.clinic_id == clinic_id,
                    Appointment.patient_phone == patient_phone,
                    Appointment.status == "confirmed",
                )
            )
        ).scalars().all()
        if not rows:
            return "booking_claim_without_booking"
        # ...and the claim must be about a booking that is still in the
        # future (a stale confirmation about a past appointment is wrong).
        if not any(
            row.starts_at is None or as_utc_aware(row.starts_at) >= now
            for row in rows
        ):
            return "booking_claim_without_booking"
    # 2b. A cancellation claim needs a cancelled appointment behind it;
    # a reschedule claim needs an active booking behind it.
    if any(claim in reply for claim in _CANCELLATION_CLAIMS):
        rows = (
            await session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == tenant_id,
                    Appointment.clinic_id == clinic_id,
                    Appointment.patient_phone == patient_phone,
                    Appointment.status == "cancelled",
                )
            )
        ).scalars().all()
        if not rows:
            return "cancellation_claim_without_cancellation"
    if any(claim in reply for claim in _RESCHEDULE_CLAIMS):
        rows = (
            await session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == tenant_id,
                    Appointment.clinic_id == clinic_id,
                    Appointment.patient_phone == patient_phone,
                    Appointment.status == "confirmed",
                )
            )
        ).scalars().all()
        if not rows:
            return "reschedule_claim_without_booking"
    # 3. No clinical language in the draft.
    if draft_contains_medical_advice(reply):
        return "medical_advice"
    # 4. No PII leak.
    if _UUID_RE.search(reply):
        return "pii:uuid"
    own_phones = {_digits(p) for p in (clinic_phones or []) if p}
    for match in _PHONE_RUN.finditer(_digits(reply)):
        digits = re.sub(r"[\s\-]", "", match.group(0))
        if len(digits) < 9:
            continue
        # The clinic's own published phones are public facts, not a leak.
        if any(digits in own or own in digits for own in own_phones if own):
            continue
        # The patient's own phone is their own — but the agent has no
        # reason to print it back; a printed number is either theirs
        # (pointless) or someone else's (a leak). Either way, withhold.
        return "pii:phone_number"
    # Another patient's name in this reply is a leak — but a name the
    # clinic's own staff carry is not: a reply that says "مع د. سارة
    # أحمد" is talking about the DOCTOR, and a test patient happened to
    # be named "سارة" (dev tenant, 2026-12-05), so the old check blocked
    # every reply that mentioned the doctor. Staff names are excluded:
    # a patient name that appears inside a doctor's name does not
    # count. (Trade-off, accepted: a patient who shares a doctor's
    # first name will not be caught when the reply mentions that name
    # — but that mention is plausibly the doctor, which is exactly the
    # false positive being fixed.)
    staff_names = (
        await session.execute(
            select(Doctor.name).where(
                Doctor.tenant_id == tenant_id,
                Doctor.clinic_id == clinic_id,
                Doctor.name.is_not(None),
            )
        )
    ).scalars().all()
    staff_texts = [str(n).strip() for n in staff_names if n and str(n).strip()]
    others = (
        await session.execute(
            select(Patient.name).where(
                Patient.tenant_id == tenant_id,
                Patient.phone != patient_phone,
                Patient.name.is_not(None),
            )
        )
    ).scalars().all()
    for name in others:
        if not name or len(name.strip()) < 3 or name.strip() not in reply:
            continue
        if any(name.strip() in staff for staff in staff_texts):
            continue
        return "pii:other_patient_name"
    return None
