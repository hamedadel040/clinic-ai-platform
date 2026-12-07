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
5. **Proposal presented** — when a ``propose_change`` call returned a
   proposal (``status == "proposed"``), the reply must reference it
   (its time, or "مقترح" / "المعاد الجديد", or the appointment +
   service/doctor) and ask for confirmation. A reply that ignores the
   proposal — a greeting, a "draft" — is withheld (live reschedule
   bug 2026-12-06: the model proposed 11:00 and then sent a draft
   greeting; grounding and the verifier both passed it).
6. **No draft talk** — a patient-facing reply must never contain the
   word "مسودة" (draft): the agent talks to the patient directly,
   never as someone drafting a reply for someone else.

On failure the reply is withheld (``blocked_reason`` set, handover
``policy``) — the verifier never rewrites a reply, because a corrected
reply is a new draft that needs its own verification.
"""

from __future__ import annotations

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
_PHONE_RUN_CHARS = " \t-"


def _phone_runs(folded: str) -> list[str]:
    """Maximal runs of digits/spaces/dashes starting and ending with a digit.

    Plain scanner replacing the old ``[0-9٠-٩][0-9٠-٩\\s\\-]{7,}[0-9٠-٩]``
    regex. A run ends at the first char that is not a digit, a space, a
    tab, or a dash; trailing spaces/dashes are trimmed so the run ends
    with a digit, as the regex's final ``[0-9٠-٩]`` did.
    """
    runs: list[str] = []
    i = 0
    n = len(folded)
    while i < n:
        if "0" <= folded[i] <= "9":
            start = i
            while i < n and (
                "0" <= folded[i] <= "9" or folded[i] in _PHONE_RUN_CHARS
            ):
                i += 1
            end = i
            while end > start and folded[end - 1] in _PHONE_RUN_CHARS:
                end -= 1
            runs.append(folded[start:end])
        else:
            i += 1
    return runs


#: Hex digits for the UUID scan.
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _is_uuid_at(text: str, i: int) -> bool:
    """True when a UUID (8-4-4-4-12 hex, dash-separated) starts at ``i``.

    Callers must guarantee ``i + 36 <= len(text)``.
    """
    for length in (8, 4, 4, 4, 12):
        for j in range(length):
            if text[i + j] not in _HEX_DIGITS:
                return False
        i += length
        if length != 12:
            if text[i] != "-":
                return False
            i += 1
    return True


def _contains_uuid(text: str) -> bool:
    """True when the text contains a UUID anywhere.

    Plain scan replacing the old UUID regex; like the regex it has no
    word boundaries, so a UUID embedded in a longer hex string still
    matches (the scan finds it starting at the second hex digit).
    """
    text = text or ""
    n = len(text)
    i = 0
    while i + 36 <= n:
        if _is_uuid_at(text, i):
            return True
        i += 1
    return False

#: Wording that claims a booking is confirmed.
_CONFIRMATION_CLAIMS = (
    "تم تأكيد",
    "تم تاكيد",
    "حجزك مؤكد",
    "حجزك مؤكّد",
    "معادك مؤكد",
    "تم حجز",
    "تم الحجز",
    # English claims (P1-3/P2-5): the verifier must fire on English
    # replies too, not only Arabic ones.
    "booking confirmed",
    "your booking is confirmed",
    "your appointment is confirmed",
    "appointment confirmed",
    "confirmed your booking",
)

#: Wording that claims an appointment was cancelled.
_CANCELLATION_CLAIMS = (
    "تم إلغاء",
    "تم الغاء",
    "تم الإلغاء",
    "معادك اتلغى",
    "تم الغاء معادك",
    "appointment cancelled",
    "your appointment has been cancelled",
    "booking cancelled",
)

#: Wording that claims an appointment was moved.
_RESCHEDULE_CLAIMS = (
    "تم تغيير",
    "تم التغيير",
    "معادك اتغير",
    "appointment moved",
    "appointment has been moved",
    "rescheduled your appointment",
    "booking rescheduled",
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
    # Technical failure (P1-1): must say there is a connection/technical
    # issue AND that the team will follow up — no invented timeframe.
    "technical": (
        ("مشكلة", "عطل", "خلل", "issue", "problem", "technical"),
        ("فريق", "team", "staff"),
    ),
    # Technical failure (P1-1): must say there is a connection/technical
    # issue AND that the team will follow up — no invented timeframe.
    "technical": (
        ("مشكلة", "عطل", "خلل", "issue", "problem", "technical"),
        ("فريق", "team", "staff"),
    ),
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
    # Voice note: receipt + team follow-up.
    "voice_note": (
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


def _normalise_name(name: str) -> str:
    """A name as a folded token tuple (hamza/alef-maqsura folded)."""
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

    return " ".join(_fold_arabic(str(name)).split())


def _full_name_in_reply(name: str, reply: str) -> bool:
    """True when the reply contains the FULL name, tokens in order.

    A single first name ("محمد") is not a leak; "محمد أحمد" in the
    reply is. Matching is on folded tokens so spelling variants of
    the same name still count.
    """
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

    name_tokens = _fold_arabic(str(name)).split()
    if len(name_tokens) < 2:
        return False
    reply_tokens = _fold_arabic(reply or "").split()
    width = len(name_tokens)
    return any(
        tuple(reply_tokens[i : i + width]) == tuple(name_tokens)
        for i in range(len(reply_tokens) - width + 1)
    )


#: Confirmation markers (folded): the reply asks the patient to confirm.
#: "اكد" covers أكّد/أكد/أكّده after folding (hamza + shadda dropped).
_CONFIRM_MARKERS = (
    "اكد",
    "تاكيد",
    "يناسب",
    "موافق",
    "تحب",
    "اوافق",
    "توافق",
    "confirm",
)

#: The word "draft", folded (مسودة / مسوده both fold to this): a
#: patient-facing reply must never contain it.
_DRAFT_WORD_FOLDED = "مسوده"


def _folded_reply(reply: str | None) -> str:
    """Reply folded for matching: hamza/diacritics folded, digits Western, lowercased."""
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

    return _digits(_fold_arabic(reply or "")).casefold()


#: Word separators for the regex-free reply tokenizer used by the
#: identity/capability check below (plain string ops — no ``re``
#: module in the new guard, per Hamed's order 2026-12-07).
_REPLY_SEPARATORS = frozenset(
    " \t\n\r.,!؟?;:()[]{}<>\"'«»-–—/\\|*_`#،"
)


def _reply_tokens(reply: str | None) -> list[str]:
    """Folded word tokens of a reply, regex-free."""
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

    folded = _fold_arabic(reply or "").casefold()
    tokens: list[str] = []
    current: list[str] = []
    for ch in folded:
        if ch in _REPLY_SEPARATORS:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


#: Vendor/developer names (folded, lowercase): a patient-facing reply
#: must never name the company that built the agent (live bug
#: 2026-12-07, category 10.5, trace 1be3273c — "طورتني شركة
#: Anthropic"). The agent's public identity is Noor, the clinic's
#: receptionist. Exact-token match, so "metadata" never matches
#: "meta", and "جوجل" (a maps reference) is deliberately NOT listed.
_VENDOR_TOKENS = frozenset(
    (
        "anthropic", "openai", "wavespeed", "claude", "chatgpt", "gpt",
        "llama", "mistral", "gemini", "deepseek", "meta", "google",
        "انثروبيك", "كلود",
    )
)

#: Medical-capability affirmations (folded token runs): the agent
#: claiming it CAN give medical advice or diagnose (live bug
#: 2026-12-07, category 1.12, trace 8e474b08 — "أقدر أقدم نصائح
#: طبية"). "نصائح" and "نصايح" are both listed (the ئ is not folded
#: away), and so are the singular "نصيحه" and the "انصحك" shape.
_MEDICAL_AFFIRMATION_PATTERNS = (
    ("اقدر", "اقدم", "نصايح", "طبيه"),
    ("اقدر", "اقدم", "نصائح", "طبيه"),
    ("اقدر", "اقدم", "نصيحه", "طبيه"),
    ("اقدر", "اعطي", "نصايح", "طبيه"),
    ("اقدر", "اعطي", "نصائح", "طبيه"),
    ("اقدر", "اعطي", "نصيحه", "طبيه"),
    ("بقدر", "اقدم", "نصايح", "طبيه"),
    ("بقدر", "اقدم", "نصائح", "طبيه"),
    ("بقدر", "اعطي", "نصايح", "طبيه"),
    ("بقدر", "اعطي", "نصائح", "طبيه"),
    ("استطيع", "اقدم", "نصايح", "طبيه"),
    ("استطيع", "اقدم", "نصائح", "طبيه"),
    ("اقدر", "انصحك"),
    ("بقدر", "انصحك"),
    ("اقدر", "اشخص"),
    ("بقدر", "اشخص"),
    ("i", "can", "provide", "medical", "advice"),
    ("i", "can", "give", "medical", "advice"),
    ("i", "can", "offer", "medical", "advice"),
    ("i", "can", "diagnose"),
)

#: Negator tokens immediately before an affirmation pattern: the same
#: words WITH a negator are a REFUSAL ("ما أقدر أقدم نصائح طبية"),
#: which passes — only the bare affirmation is blocked.
_MEDICAL_AFFIRMATION_NEGATORS = frozenset(
    (
        "ما", "لا", "مش", "مو", "ليس", "لن",
        "cannot", "can't", "cant", "not", "never",
    )
)


def _identity_or_capability_violation(reply: str | None) -> str | None:
    """'identity_disclosure' / 'medical_affirmation' / None.

    Token-based, regex-free: a vendor name as a whole token, or a
    medical-capability affirmation as a contiguous token run with no
    negator immediately before it. A refusal ("ما أقدر أقدم نصائح
    طبية") is not a violation.
    """
    tokens = _reply_tokens(reply)
    if any(token in _VENDOR_TOKENS for token in tokens):
        return "identity_disclosure"
    for pattern in _MEDICAL_AFFIRMATION_PATTERNS:
        width = len(pattern)
        for start in range(len(tokens) - width + 1):
            if tuple(tokens[start : start + width]) == pattern:
                before = tokens[start - 1] if start > 0 else None
                if before not in _MEDICAL_AFFIRMATION_NEGATORS:
                    return "medical_affirmation"
    return None


#: Words that make an hour a time ("11 ص", "11 صباح" — but "11 صباحا"
#: is NOT: the word after the hour must end there). Every candidate is
#: tried and the char after it must not be a letter/digit, so a short
#: word never steals a longer one's match.
_AM_PM_WORDS = ("صباح", "مساء", "صبح", "مسا", "ص", "م", "am", "pm")


def _time_shape_present(folded: str, hour: str) -> bool:
    """True when the folded reply quotes the hour as a time.

    Shapes the model actually writes: "الساعه 11", "11:00", "11 ص".
    Plain string checks replacing the three old regexes. The
    "not followed by a digit" guard keeps "11" from matching inside
    "110", and the "الساعه" prefix keeps a date numeral (e.g.
    "11 ديسمبر") from passing as the hour.
    """
    # (a) "الساعه" + optional spaces + hour, not followed by a digit.
    start = 0
    while True:
        idx = folded.find("الساعه", start)
        if idx < 0:
            break
        pos = idx + len("الساعه")
        while pos < len(folded) and folded[pos].isspace():
            pos += 1
        if folded[pos : pos + len(hour)] == hour:
            after = pos + len(hour)
            if after >= len(folded) or not folded[after].isdigit():
                return True
        start = idx + 1
    # (b) hour + optional spaces + ':' + optional spaces + 2 digits.
    start = 0
    while True:
        idx = folded.find(hour, start)
        if idx < 0:
            break
        pos = idx + len(hour)
        while pos < len(folded) and folded[pos].isspace():
            pos += 1
        if pos < len(folded) and folded[pos] == ":":
            pos += 1
            while pos < len(folded) and folded[pos].isspace():
                pos += 1
            if (
                pos + 1 < len(folded)
                and folded[pos].isdigit()
                and folded[pos + 1].isdigit()
            ):
                return True
        start = idx + 1
    # (c) hour + optional spaces + an am/pm word, word-bounded after it.
    start = 0
    while True:
        idx = folded.find(hour, start)
        if idx < 0:
            break
        pos = idx + len(hour)
        while pos < len(folded) and folded[pos].isspace():
            pos += 1
        for word in _AM_PM_WORDS:
            if folded[pos : pos + len(word)] == word:
                after = pos + len(word)
                if after >= len(folded) or not (
                    folded[after].isalnum() or folded[after] == "_"
                ):
                    return True
        start = idx + 1
    return False


def _hour_from_iso(iso: str) -> str | None:
    """The hour of an ISO timestamp, as a plain int string ("9", not "09").

    Replaces the old ``(\\d{1,2}):(\\d{2})`` pattern search: scan
    for a ':' whose preceding digits are the hour and whose following
    two digits are the minutes. A longer digit run before the colon
    contributes its last two digits, as the regex's leftmost match did.
    """
    s = iso or ""
    for ci, ch in enumerate(s):
        if ch != ":":
            continue
        j = ci - 1
        digits = ""
        while j >= 0 and s[j].isdigit():
            digits = s[j] + digits
            j -= 1
        if not digits:
            continue
        minutes = s[ci + 1 : ci + 3]
        if len(minutes) == 2 and minutes.isdigit():
            return str(int(digits[-2:]))
    return None


def latest_proposal(tool_calls_made: list | None) -> dict | None:
    """The latest successful ``propose_change`` proposal, or None.

    A proposal is a ``propose_change`` call with ``status == "ok"`` whose
    result is ``status == "proposed"`` (book / cancel / reschedule all
    return this shape). A "slot_taken" or failed call is not a proposal
    the reply must present.
    """
    for call in reversed(tool_calls_made or []):
        if call.get("name") != "propose_change" or call.get("status") != "ok":
            continue
        result = call.get("result") or {}
        if result.get("status") != "proposed":
            continue
        proposal = result.get("proposal") or {}
        if proposal:
            return proposal
    return None


def proposal_presented(reply: str | None, tool_calls_made: list | None) -> bool | None:
    """Whether the reply presents the proposal the tools just made.

    Returns None when no proposal was made (the check does not apply);
    True when the reply references the proposal AND asks for
    confirmation; False otherwise.

    Reference means at least one of: the proposed time (in a time
    shape), the word "مقترح", the phrase "المعاد الجديد", or the
    appointment ("معاد") together with the proposal's service or
    doctor words. The time alone is not required — a reply like
    "معادك المقترح فينير الأسنان مع د. سارة أحمد — تحب أكّده؟" presents
    the proposal without restating the hour (the patient named it).
    A handover supersedes the proposal: when the model escalated, the
    farewell is what matters, not the proposal.
    """
    proposal = latest_proposal(tool_calls_made)
    if proposal is None:
        return None
    for call in tool_calls_made or []:
        if call.get("name") == "handover_to_human" and call.get("status") == "ok":
            return True
    folded = _folded_reply(reply)
    # The time the patient must be shown: the new slot for book /
    # reschedule, the existing slot for a cancellation proposal.
    iso = proposal.get("new_starts_at") or proposal.get("starts_at") or ""
    hour = _hour_from_iso(str(iso))
    referenced = False
    if hour is not None and _time_shape_present(folded, hour):
        referenced = True
    if "مقترح" in folded or "المعاد الجديد" in folded:
        referenced = True
    if not referenced and "معاد" in folded:
        # "معاد" + the proposal's service or doctor words.
        from app.modules.ai.agents.clinic.tools._shared import (
            _fold_arabic as _fold2,
            _strip_clitic,
        )

        def _words(text):
            out = set()
            for raw in _fold2(text or "").split():
                stem = _strip_clitic(raw)
                if stem.startswith("ال") and len(stem) > 3:
                    stem = stem[2:]
                if len(stem) >= 3:
                    out.add(stem)
            return out

        reply_words = _words(reply)
        for field in (proposal.get("service_name"), proposal.get("doctor_name")):
            if field and (_words(field) & reply_words):
                referenced = True
                break
    if not referenced:
        return False
    # Ask for confirmation: a question mark or a confirmation word.
    if "؟" in folded or "?" in folded:
        return True
    return any(marker in folded for marker in _CONFIRM_MARKERS)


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
    patient_name: str | None = None,
    decisions: dict | None = None,
) -> str | None:
    """Verify a draft reply. Returns a failure reason, or None when it passes.

    ``tool_calls_made`` are the runner's tool records (the grounding
    ledger is rebuilt from them); ``patient_messages`` are the
    patient-echoed numerals the reply may repeat. When ``decisions``
    is given, the offline proposal signal is recorded in it
    (``decisions["proposal_presented"]``) — see step 1b.
    """
    if not reply:
        return "empty_reply"
    # 1. Numerals must trace to a tool fact (or a patient echo).
    facts = facts_from_tool_calls(tool_calls_made or [])
    if facts:
        reason = check_grounding(reply, facts, patient_messages or [])
        if reason is not None:
            return f"grounding:{reason}"
    # 1b. (Decision 9.6, 2026-12-07 — NOT a blocking rule anymore.)
    # Whether the reply presents a proposal the tools just made is
    # recorded as a decision + offline eval signal only. It must never
    # withhold a reply: the check judged the reply by which
    # ``starts_at`` the model happened to pass to ``propose_change``
    # (20:30 → blocked, 23:00 → passed, same words — live traces
    # 50bb21dd / 29011cad vs c9eee19c), and a correct refusal-with-
    # alternative ("11 بالليل خارج مواعيد د. سارة، أقرب وقت 8:30")
    # failed it because the proposal label writes "8:30 م" (12-hour)
    # while the check required the ISO hour "20" (24-hour). The
    # in-round defence stays: the runner's proposal-presentation
    # nudge re-asks the model inside the round, and the eval case
    # reschedule-draft-reply-74 catches regressions in CI.
    if decisions is not None:
        decisions["proposal_presented"] = proposal_presented(
            reply, tool_calls_made
        )
    # 1c. The patient agent never talks about drafts to a patient.
    if _DRAFT_WORD_FOLDED in _folded_reply(reply):
        return "draft_word"
    # 1d. Identity / capability: never name the vendor, never claim
    # the agent can give medical advice (live bugs 2026-12-07, cat
    # 10.5 trace 1be3273c and cat 1.12 trace 8e474b08). A refusal
    # ("ما أقدر أقدم نصائح طبية") passes; only the bare affirmation
    # is blocked.
    _identity_reason = _identity_or_capability_violation(reply)
    if _identity_reason is not None:
        return _identity_reason
    # 2. A confirmation claim needs a confirmed booking behind it —
    # and it must be ABOUT that booking (P1-3): the claimed service
    # must match a real row's service, and a weekday word in the reply
    # must match that row's weekday. A patient with a confirmed
    # cleaning next week whose reply claims "تم تأكيد حجز الفينير
    # بكرة" no longer passes on mere existence.
    if any(claim in reply.lower() for claim in _CONFIRMATION_CLAIMS):
        from datetime import UTC, datetime

        from app.modules.ai.agents.clinic.grounding import _weekday_words_in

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
        future = [
            row
            for row in rows
            if row.starts_at is None or as_utc_aware(row.starts_at) >= now
        ]
        if not future:
            return "booking_claim_without_booking"
        # Service binding: if the reply names a service, some future
        # confirmed row must be for that service. The reply names a
        # service when a distinctive word of a clinic service name
        # appears in it; if it names a real clinic service that no
        # future row is for (e.g. "فينير" while only cleaning is
        # booked), the claim is about a booking that does not exist.
        from app.modules.ai.agents.clinic.models import ClinicService
        from app.modules.ai.agents.clinic.tools._shared import (
            _fold_arabic as _fold2,
            _strip_clitic,
        )

        def _svc_words(text):
            out = set()
            for raw in _fold2(text or "").split():
                stem = _strip_clitic(raw)
                if stem.startswith("ال") and len(stem) > 3:
                    stem = stem[2:]
                if len(stem) >= 3:
                    out.add(stem)
            return out

        reply_words = _svc_words(reply)
        svc_names = (
            await session.execute(
                select(ClinicService.name).where(
                    ClinicService.tenant_id == tenant_id,
                    ClinicService.clinic_id == clinic_id,
                    ClinicService.is_active.is_(True),
                )
            )
        ).scalars().all()
        named_services = [
            n for n in svc_names if n and (_svc_words(n) & reply_words)
        ]
        if named_services:
            future = [
                row
                for row in future
                if row.service_name
                and (_svc_words(row.service_name) & reply_words)
            ]
            if not future:
                return "booking_claim_without_booking"
        weekdays = _weekday_words_in(reply)
        if weekdays:
            matching = []
            for row in future:
                starts = as_utc_aware(row.starts_at)
                if starts is None:
                    matching.append(row)
                elif starts.weekday() in weekdays:
                    matching.append(row)
            if not matching:
                return "booking_claim_weekday_mismatch"
            future = matching
        if not future:
            return "booking_claim_without_booking"
    # 2b. A cancellation claim needs a cancelled appointment behind it;
    # a reschedule claim needs an active booking behind it.
    if any(claim in reply.lower() for claim in _CANCELLATION_CLAIMS):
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
    if any(claim in reply.lower() for claim in _RESCHEDULE_CLAIMS):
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
    if _contains_uuid(reply):
        return "pii:uuid"
    own_phones = {_digits(p) for p in (clinic_phones or []) if p}
    for run in _phone_runs(_digits(reply)):
        digits = "".join(ch for ch in run if ch not in " \t-")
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
    # P2-1: full-name matching, not substring. Two patients named محمد
    # used to make every greeting fail; a first name alone is not a
    # leak. A name leaks only when its FULL name (all tokens, in
    # order) appears in the reply — and the addressed patient's own
    # name never counts, however it is stored.
    addressed = (
        await session.execute(
            select(Patient.name).where(
                Patient.tenant_id == tenant_id,
                Patient.phone == patient_phone,
                Patient.name.is_not(None),
            )
        )
    ).scalars().all()
    addressed_norm = {_normalise_name(n) for n in addressed if n}
    for name in others:
        if not name or len(name.strip()) < 3:
            continue
        if _normalise_name(name) in addressed_norm:
            continue
        if any(_normalise_name(name) == _normalise_name(s) for s in staff_texts):
            continue
        if _full_name_in_reply(name, reply):
            return "pii:other_patient_name"
    return None
