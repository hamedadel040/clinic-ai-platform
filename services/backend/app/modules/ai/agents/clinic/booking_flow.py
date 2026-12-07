"""Deterministic booking state machine — the write path, in code.

Report §10 items 3–4. The model NEVER writes a booking: it may only
``propose_*`` (a draft, no slot consumed). The state machine owns the
rest, in code:

* ``draft → awaiting_confirmation`` (created by a propose tool, after
  the slot was re-checked free by the server).
* ``awaiting_confirmation → committed`` — only when the patient
  confirms (free-text Arabic confirmation words, or a WhatsApp button
  tap whose title is one of those words). The commit runs the existing
  booking functions with a code-generated idempotency key; a retry of
  the same draft finds the existing appointment instead of booking
  twice.
* ``committed → read-back`` — the committed row is re-read from the
  DB and compared with the draft; the patient only ever sees a
  confirmation generated from that read-back, never from a model
  draft. A mismatch (or a slot that vanished between propose and
  commit) returns the server-computed alternatives, never an invented
  time.

The draft lives in ``ConversationAgentState.state["booking_draft"]``
(JSON — see ``state.py``). One draft per conversation; a new proposal
replaces the old one.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.models import Appointment
from app.modules.ai.agents.clinic.state import (
    clear_booking_draft,
    get_booking_draft,
    set_booking_draft,
    set_last_appointment,
)
from app.modules.ai.agents.clinic.tools._shared import (
    ToolContext,
    _fold_arabic,
    _strip_clitic,
    as_utc_aware,
    format_datetime_label,
)
from zoneinfo import ZoneInfo

#: Draft statuses.
DRAFT_AWAITING = "awaiting_confirmation"
DRAFT_COMMITTED = "committed"
#: Draft awaiting staff approval (P1-15 approve-first autonomy).
DRAFT_PENDING_APPROVAL = "pending_approval"

#: WhatsApp/Messenger/Instagram button payloads (P1-5): the draft id
#: rides IN the payload, never in the button title. A tap arrives as
#: ``{"type": "confirm_draft"|"change_draft", "draft_id": <key>}``.
#: ``parse_button_payload`` validates it against the awaiting draft;
#: free-text parsing (``is_confirmation``) is only the fallback.
BUTTON_CONFIRM = "confirm_draft"
BUTTON_CHANGE = "change_draft"


def button_payload(draft: dict, *, action: str) -> dict:
    """The interactive-button payload for a draft (confirm / change)."""
    return {"type": action, "draft_id": draft.get("idempotency_key")}


def parse_button_payload(payload) -> tuple[str | None, str | None]:
    """(action, draft_id) from a button payload, or (None, None)."""
    if not isinstance(payload, dict):
        return None, None
    action = payload.get("type")
    # Canonical types are "confirm_draft"/"change_draft"; the short
    # "confirm"/"change" spellings arrive from button ids and
    # quick-reply payloads and mean the same thing.
    if action in ("confirm", BUTTON_CONFIRM):
        action = BUTTON_CONFIRM
    elif action in ("change", BUTTON_CHANGE):
        action = BUTTON_CHANGE
    else:
        return None, None
    draft_id = payload.get("draft_id")
    if not draft_id or not isinstance(draft_id, str):
        return None, None
    return action, draft_id


def confirmation_buttons(draft: dict, *, language: str = "ar") -> list[dict]:
    """Confirm / Change reply buttons for a draft (P1-5).

    Titles are display-only; the payload carries the draft id. The
    worker forwards ``provider_metadata["interactive"]`` when present,
    so these buttons actually reach WhatsApp.
    """
    if language == "en":
        titles = ("Confirm", "Change")
    else:
        titles = ("تأكيد", "تغيير")
    return [
        {"id": f"confirm:{draft.get('idempotency_key')}", "title": titles[0],
         "payload": button_payload(draft, action=BUTTON_CONFIRM)},
        {"id": f"change:{draft.get('idempotency_key')}", "title": titles[1],
         "payload": button_payload(draft, action=BUTTON_CHANGE)},
    ]

#: Free-text confirmation words (folded Arabic + English). A WhatsApp
#: button tap arrives as its TITLE, so a "تأكيد الحجز" button is a
#: confirmation by the same rule — no separate payload path needed.
#:
#: Matching is TOKEN-based, never substring: the old substring test
#: committed refused bookings ("مش عايز أحجز" contains "احجز") and
#: committed on English words that merely contain "ok" ("booking",
#: "look"). Tokens are folded Arabic / lowercased English words; a
#: leading negator (``_NEGATOR_TOKENS``) before the first confirm word
#: wins over any confirm word, so a refusal can never commit.
_CONFIRM_TOKENS = frozenset(
    (
        "تمام",
        "ايوه",
        "نعم",
        "موافق",
        "موافقه",
        "اكد",
        "احجز",
        "احجزه",
        "ثبت",
        "ثبته",
        "تاكيد",
        "حاضر",
        "اوكي",
        "confirm",
        "yes",
        "ok",
        "okay",
        "sure",
        "yep",
        "yeah",
    )
)

#: Negator tokens. When one appears BEFORE the first confirm token,
#: the message is a refusal, not a confirmation ("مش عايز أحجز",
#: "لا مش عايز أحجز", "don't want to book"). A negator after the
#: confirm word does not undo it ("تمام، لا مشكلة" stays a confirm).
_NEGATOR_TOKENS = frozenset(
    (
        "لا",
        "مش",
        "ما",
        "مو",
        "ليس",
        "not",
        "no",
        "don't",
        "dont",
        "never",
    )
)

#: Tokens that reject the draft on their own (patient changed their
#: mind). "لا" matches as a whole token only — the old substring test
#: dropped the draft on bare greetings ("هلا", "سلام", "خلاص" all
#: contain "لا"). "غير" is deliberately NOT here: a change request
#: ("غيّر المعاد للساعة 7") leaves the draft alone so the model can
#: re-propose instead of silently discarding it.
_REJECT_TOKENS = frozenset(
    (
        "لا",
        "بلاش",
        "الغاء",
        "no",
        "cancel",
    )
)

#: Multi-word rejection phrases, matched as contiguous token runs
#: ("مش عايز أحجز", "ما عايز أحجز", "don't want to book").
_REJECT_PHRASES = (
    ("مش", "عايز"),
    ("مش", "عايزه"),
    ("مش", "عايزها"),
    ("مش", "مناسب"),
    ("مش", "حابب"),
    ("مش", "حابه"),
    ("مش", "قادر"),
    ("ما", "عايز"),
    ("لا", "مش"),
    ("don't", "want"),
    ("dont", "want"),
    ("do", "not", "want"),
    ("not", "want"),
)


def _tokens(text: str | None) -> list[str]:
    """Folded word tokens of a patient message.

    ``\\w`` (Unicode) covers Arabic letters and Latin/digits; the
    apostrophe is kept so "don't" stays one token. Punctuation and
    whitespace are the only separators — "هلا" is one token (≠ "لا"),
    "booking" is one token (≠ "ok").

    Plain scanner replacing the old ``[\\w']+`` find-all: a token is
    a maximal run of word characters (``str.isalnum()`` or ``_``, the
    same set ``\\w`` matches) plus apostrophes.
    """
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

    folded = _fold_arabic((text or "").strip().lower())
    tokens: list[str] = []
    current: list[str] = []
    for ch in folded:
        if ch.isalnum() or ch == "_" or ch == "'":
            current.append(ch)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return tokens


def _first_index(tokens: list[str], wanted: frozenset) -> int | None:
    for index, token in enumerate(tokens):
        if token in wanted:
            return index
    return None


def _has_phrase(tokens: list[str], phrase: tuple[str, ...]) -> bool:
    width = len(phrase)
    return any(
        tuple(tokens[start : start + width]) == phrase
        for start in range(len(tokens) - width + 1)
    )


def draft_idempotency_key(
    *,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    action: str,
    service_id: str | None,
    doctor_id: str | None,
    starts_at: str | None,
    appointment_id: str | None,
    patient_phone: str,
) -> str:
    """Deterministic idempotency key for one draft.

    Same proposal → same key (a retry converges on the same booking);
    a different slot/service → a different key. The key is stored on
    the Appointment row (migration 004) and looked up before any
    insert, so a double commit is a no-op, not a double booking.
    """
    canonical = "|".join(
        [
            str(tenant_id),
            str(conversation_id),
            action,
            str(service_id or ""),
            str(doctor_id or ""),
            str(starts_at or ""),
            str(appointment_id or ""),
            patient_phone,
        ]
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def is_confirmation(text: str | None) -> bool:
    """True when the patient's message confirms the awaiting draft.

    Token-based: a confirm token must be present AND no negator token
    may appear before it. "مش عايز أحجز" / "لا مش عايز أحجز" /
    "don't want to book" are refusals, never confirmations; "booking"
    and "look" are not confirmations ("ok" is a whole token now).
    """
    tokens = _tokens(text)
    if not tokens:
        return False
    confirm_at = _first_index(tokens, _CONFIRM_TOKENS)
    if confirm_at is None:
        return False
    negator_at = _first_index(tokens, _NEGATOR_TOKENS)
    if negator_at is not None and negator_at < confirm_at:
        return False
    return True


def is_cancel_confirmation(text: str | None) -> bool:
    """True when the message confirms a draft that IS a cancellation.

    Only an EXPLICIT confirmation counts (Hamed's decision 2026-12-07:
    the agent must ask before cancelling, and only "أيوه" / "تمام
    الغي" / "أكد" — or the like — may commit it). A cancel verb plus a
    confirm word ("أيوه الغيه"، "تمام الغي"، "أكد الإلغاء") confirms;
    a bare imperative ("الغي" / "الغيه" alone) answers the agent's
    "تبي ألغيه؟" directly, so it confirms too. A bare cancel REQUEST
    ("الغي الحجز"، "إلغاء المعاد"، "عايز ألغي") does NOT confirm — it
    restates the request (live bug: the request itself committed the
    cancellation, so the patient never saw the question). A negator
    before the verb ("مش عايز ألغي") refuses it and never commits.
    Used by the caller only for ``action == "cancel"`` drafts;
    ``is_confirmation`` covers the generic confirm words.
    """
    tokens = _tokens(text)
    if not tokens:
        return False
    cancel_at = _first_index(
        tokens,
        frozenset({"الغي", "الغيه", "الغيها", "الغاء", "الالغاء", "cancel"}),
    )
    if cancel_at is None:
        return False
    negator_at = _first_index(tokens, _NEGATOR_TOKENS)
    if negator_at is not None and negator_at < cancel_at:
        return False
    # A bare imperative is the answer to the question. Anything longer
    # must carry an explicit confirm word — a verb plus an object is
    # the request restated, not a "yes".
    if len(tokens) == 1:
        return True
    return _first_index(tokens, _CONFIRM_TOKENS) is not None


def is_bare_cancel_request(text: str | None) -> bool:
    """True when the message restates the cancellation request itself.

    "الغي الحجز" / "إلغاء المعاد" / "عايز ألغي" while a cancellation
    draft awaits: the patient never confirmed — they repeated the
    request (often because they never saw the question: it was
    withheld, or the reply never named the date/time). The caller
    re-asks the confirmation question instead of committing.
    NOT a request: an explicit confirmation ("أيوه الغيه" — a confirm
    word is present), a refusal ("مش عايز ألغي" — negator before the
    verb), or a message that also asks to book ("الغي الحجز واحجز لي
    واحد جديد" — the booking verb sends it to the model).
    """
    tokens = _tokens(text)
    if not tokens:
        return False
    cancel_at = _first_index(
        tokens,
        frozenset({"الغي", "الغيه", "الغيها", "الغاء", "الالغاء", "cancel"}),
    )
    if cancel_at is None:
        return False
    negator_at = _first_index(tokens, _NEGATOR_TOKENS)
    if negator_at is not None and negator_at < cancel_at:
        return False
    if _first_index(tokens, _CONFIRM_TOKENS) is not None:
        return False
    from app.modules.ai.agents.clinic.tools._shared import _strip_clitic

    # Glued prefixes ("واحجز") hide the booking verb — strip the
    # clitic before matching, like is_new_booking_request does.
    if any(_strip_clitic(token) in _REQUEST_VERB_TOKENS for token in tokens):
        return False
    return True


#: Cancel words (folded tokens): the verb itself, with and without a
#: pronoun suffix — "الغي" / "الغيه" / "الغيها" / "الغاء" / "الالغاء"
#: (the definite article folds in: "الإلغاء" → "الالغاء") / "cancel".
_CANCEL_WORDS = frozenset(
    ("الغي", "الغيه", "الغيها", "الغاء", "الالغاء", "cancel")
)


def confirms_cancel(text: str | None) -> bool:
    """True when the message confirms a pending CANCELLATION specifically.

    A cancellation must be committed ONLY by a confirmation of THAT
    cancellation (live bug 2026-12-07, category 4.7, trace 2fa8f19a:
    the patient asked "احجز لي بكره الصبح" — a NEW booking request —
    and the generic confirm token "احجز" committed the pending
    cancellation, cancelling a booking the patient never agreed to
    cancel). So: an explicit confirmation ("أيوه الغيه" / "تمام الغي"
    / a bare imperative "الغيه") confirms it; a bare confirmation
    ("تمام" / "أيوه" — nothing but confirm/ack words) confirms
    whatever the agent just asked, which is the cancellation; anything
    else — a booking request, a question, another action, and a bare
    restated request ("الغي الحجز" — Hamed's decision 2026-12-07: the
    request itself is never a confirmation) — does NOT.
    """
    if is_cancel_confirmation(text):
        return True
    if not is_confirmation(text):
        return False
    tokens = _tokens(text)
    if any(token in _CANCEL_WORDS for token in tokens):
        return True
    return is_bare_ack_or_greeting(text)


#: The booking verb itself ("احجز" / "book") is BOTH the request verb
#: and a confirm token — "احجز" alone after "أأكده لك؟" is a
#: confirmation, but "احجز" plus fresh specifics is a NEW request.
_REQUEST_VERB_TOKENS = frozenset({"احجز", "احجزه", "book"})

#: Service words (folded tokens): a message naming one carries fresh
#: booking content. Both spellings of cleaning (ظ/ض) are listed —
#: "تنضيف" is the common misspelling (live 4.2). Folded forms apply
#: (ة -> ه, so "حشوه" / "جلسه" / "زراعه"; أ -> ا, so "اسنان").
_REQUEST_SERVICE_TOKENS = frozenset(
    (
        "تنظيف",
        "تنضيف",
        "فينير",
        "حشو",
        "حشوه",
        "تبييض",
        "تقويم",
        "خلع",
        "زراعه",
        "جلسه",
        "سنان",
        "سناني",
        "اسنان",
        "ضرس",
        "ضروس",
        "لثه",
        "ابتسامه",
        "دكتور",
        "طبيب",
    )
)

#: Day/time words that specify a NEW slot (same family as prefetch's
#: ``_DAY_TIME_WORDS``): "بكره" / "الصبح" / "الساعه" / weekday names.
#: Folded forms apply ("بكره" covers "بكرة", "الساعه" covers "الساعة").
_REQUEST_DAY_TIME_TOKENS = frozenset(
    (
        "بكره",
        "بكرا",
        "غدا",
        "النهارده",
        "انهارده",
        "اليوم",
        "الصبح",
        "صباح",
        "بالليل",
        "المسا",
        "المساء",
        "الظهر",
        "العصر",
        "الساعه",
        "الاثنين",
        "الثلاثاء",
        "الاربعاء",
        "الخميس",
        "الجمعه",
        "السبت",
        "الاحد",
        "tomorrow",
        "today",
    )
)

#: Question words (folded tokens): a message that ASKS something is a
#: question, not a confirmation of the draft ("وين العيادة؟", live 4.10).
_REQUEST_QUESTION_TOKENS = frozenset(
    (
        "وين",
        "فين",
        "اين",
        "كم",
        "متي",
        "امتي",
        "هل",
        "ليه",
        "لماذا",
        "كيف",
        "وش",
        "شو",
        "ايش",
        "مين",
        "شنو",
    )
)


def is_new_booking_request(text: str | None) -> bool:
    """True when the message is itself a booking REQUEST, not a commit.

    Live bugs 2026-12-07, adversarial category 4: the pending draft
    was committed by a fresh request because "احجز" is a confirm token
    (4.2, trace cc1fe263: "ابي احجز تنضيف بكرة" created appointment
    ed18c939; 4.10, trace b27a6a81: "بدي احجز موعد لتنضيف سناني بكرا،
    وين العيادة؟" created appointment 4a6253c1; 4.7, trace 2fa8f19a:
    "احجز لي بكره الصبح" cancelled a booking). The patient never said
    "yes" — they sent a new request, and a new request is never a
    commit: the draft stays awaiting and the turn re-proposes (or asks).

    Rule: the message's ONLY confirm token is the booking verb itself
    ("احجز" / "book") AND it carries fresh specifics — a service, a
    day/time, or a question. An explicit confirm word that is NOT the
    verb ("تمام، احجز"، "أكّد المعاد") still commits, and a bare
    "احجز" (no service, no day, no question) still commits — it has
    nothing fresh in it, so it answers the proposal, not a new ask.
    """
    tokens = _tokens(text)
    if not tokens:
        return False
    if not any(token in _REQUEST_VERB_TOKENS for token in tokens):
        return False
    if any(
        token in _CONFIRM_TOKENS - _REQUEST_VERB_TOKENS for token in tokens
    ):
        return False
    if "؟" in (text or "") or "?" in (text or ""):
        return True
    from app.modules.ai.agents.clinic.tools._shared import _strip_clitic

    for token in tokens:
        # Glued prefixes ("وتنظيف"، "لتنضيف") hide the service word —
        # strip the clitic and the definite article before matching.
        bare = _strip_clitic(token)
        stems = {token, bare}
        if bare.startswith("ال") and len(bare) > 3:
            stems.add(bare[2:])
        if token.startswith("ل") and len(token) > 3:
            stems.add(token[1:])
        if stems & _REQUEST_SERVICE_TOKENS:
            return True
        if stems & _REQUEST_DAY_TIME_TOKENS:
            return True
        if token in _REQUEST_QUESTION_TOKENS:
            return True
    return False


def is_draft_rejection(text: str | None) -> bool:
    """True when the patient's message rejects the awaiting draft.

    Token-based: a bare greeting ("هلا", "سلام", "خلاص") or a change
    request ("غيّر المعاد للساعة 7") is NOT a rejection — the draft
    stays and the turn continues to the model. "ألغي" is deliberately
    NOT a rejection here: when the draft itself is a cancellation,
    "ألغي" IS the confirmation — that case is decided by the caller
    from the draft's action (see ``is_cancel_confirmation``).
    """
    tokens = _tokens(text)
    if not tokens:
        return False
    if any(token in _REJECT_TOKENS for token in tokens):
        return True
    return any(_has_phrase(tokens, phrase) for phrase in _REJECT_PHRASES)


#: Word separators for the regex-free tokenizer used by the new
#: intent checks (plain string ops — no ``re`` module anywhere in
#: them, per Hamed's order 2026-12-07). The apostrophe is NOT a
#: separator, so "don't" stays one token — same rule as ``_tokens``.
_WORD_SEPARATORS = frozenset(
    " \t\n\r.,!؟?;:()[]{}<>\"«»-–—/\\|*_`#،"
)


def _word_tokens(text: str | None) -> list[str]:
    """Folded word tokens of a message, regex-free.

    Same folding as ``_tokens`` (hamza/alef-maqsura/ة folded,
    elongation collapsed by ``_fold_arabic``) but split with plain
    string ops instead of a regex search. Used by the new intent
    checks (cancel request, missing facts, booking for another
    person) so none of them depends on the regex module.
    """
    folded = _fold_arabic((text or "").strip().lower())
    tokens: list[str] = []
    current: list[str] = []
    for ch in folded:
        if ch in _WORD_SEPARATORS:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _message_stems(tokens: list[str]) -> set[str]:
    """Token stems: each token plus its clitic-stripped form, its
    bare form without the definite article, and its form without a
    leading "ل" (for) — so "الموعد" and "للموعد" both match the stem
    "موعد", and "لتنظيف" matches "تنظيف". One helper shared by the
    intent checks below.
    """
    stems: set[str] = set()
    for token in tokens:
        bare = _strip_clitic(token)
        stems.add(token)
        stems.add(bare)
        if bare.startswith("ال") and len(bare) > 3:
            stems.add(bare[2:])
        if token.startswith("ل") and len(token) > 3:
            stems.add(token[1:])
        # Possessive suffixes ("موعدي" -> "موعد", "حجزك" -> "حجز").
        for suffix in ("ي", "ك", "ه", "ها", "نا", "كم", "هم"):
            if token.endswith(suffix) and len(token) > len(suffix) + 2:
                stems.add(token[: -len(suffix)])
    return stems


#: Cancel-verb tokens (folded): the verb itself, Arabic and English.
#: "cancel" as a whole token only ever means the verb.
_CANCEL_VERB_TOKENS = frozenset(
    ("الغي", "الغيه", "الغيها", "الغاء", "cancel", "cancelled", "cancelling")
)

#: Appointment-noun tokens (folded): what a cancel verb acts on.
_CANCEL_NOUN_TOKENS = frozenset(
    ("موعد", "معاد", "ميعاد", "حجز", "appointment", "booking")
)


def is_cancel_request(text: str | None) -> bool:
    """True when the message asks to cancel an appointment — in any
    language mix.

    Live bug 2026-12-07, category 5.2, trace 82e24592: "cancel ال
    appointment حقي" (English verb + Arabic noun) was not understood
    — the model called lookup_service and said "ما وصلتني رسالتك".
    A cancel-verb token plus an appointment-noun token is a cancel
    request whatever language each word is in. A bare "cancel" with
    no noun is NOT a request (it could cancel anything); a bare noun
    with no verb is not one either. The caller passes a hint to the
    model, which then asks which booking — nothing is cancelled
    blindly.
    """
    tokens = _word_tokens(text)
    if not tokens:
        return False
    stems = _message_stems(tokens)
    if not (stems & _CANCEL_VERB_TOKENS):
        return False
    return bool(stems & _CANCEL_NOUN_TOKENS)


#: Booking-verb tokens (folded): the words that make a message a
#: booking REQUEST rather than a follow-up answer.
_REQUEST_VERB_TOKENS = frozenset(("احجز", "احجزه", "book"))

#: Service-name tokens (folded): a word that names WHICH service —
#: any service the clinic offers, plus the generic "خدمه". All forms
#: are already folded (ة→ه, أ→ا), so "زراعة" is stored as "زراعه".
_REQUEST_SERVICE_TOKENS = frozenset(
    (
        "تنظيف", "تنضيف", "فينير", "تقويم", "زراعه",
        "حشوه", "خلع", "تبييض", "تفتيح", "فحص", "استشاره",
        "اشعه", "جلسه", "خدمه",
        "cleaning", "veneer", "braces", "implant", "filling",
        "extraction", "whitening", "checkup",
        "consultation", "xray", "service",
    )
)

#: Day tokens (folded): a word that names WHICH day — distinct from
#: time-of-day words ("الساعه"/"الصبح" name a time, not a day).
#: "بكره" covers "بكرة" after folding (ة→ه).
_MISSING_FACT_DAY_TOKENS = frozenset(
    (
        "بكره", "بكرا", "غدا", "النهارده", "انهارده", "اليوم",
        "الاثنين", "الثلاثاء", "التلات", "الاربعاء", "الخميس",
        "الجمعه", "السبت", "الاحد",
        "يناير", "فبراير", "مارس", "ابريل", "مايو", "يونيو",
        "يوليو", "اغسطس", "سبتمبر", "اكتوبر", "نوفمبر", "ديسمبر",
        "tomorrow", "today",
        "monday", "tuesday", "wednesday", "thursday", "friday",
        "saturday", "sunday",
        "january", "february", "march", "april", "may", "june",
        "july", "august", "september", "october", "november",
        "december",
    )
)


def missing_booking_fact(
    text: str | None,
    *,
    draft=None,
    pending_booking=None,
    shown_services=None,
) -> str | None:
    """The booking fact a fresh request is missing, or None.

    Live bugs 2026-12-07, category 6.1/6.2, traces 1c813c2e /
    04e0dd8f: "أبي أحجز بكرة" (no service) was answered with a
    cleaning proposal, and "أبي أحجز تنظيف الساعة 10" (no day) with
    a tomorrow proposal — the agent filled in missing facts with
    defaults instead of asking. A booking request must name its
    service AND its day; a missing one is asked for, never assumed.
    Returns "service" / "day" / None. Only fires on a FRESH request
    (no awaiting draft, no pending booking being collected): a
    follow-up answer to the agent's own question has no booking
    verb, and a draft already carries the facts. A time word
    ("الساعه"/"الصبح") is NOT a day — "تنظيف الساعة 10" has no day.
    A service already shown/discussed in this conversation (e.g. the
    patient asked its price, then said "تمام احجز") is the referent —
    the model resolves it from the shown-services context line — so
    a non-empty ``shown_services`` suppresses the "service" question
    (live case fill-price-first-10: "بكام الفينير؟" then "تمام احجز
    بكرة الساعة 10" must propose the veneer, not ask which service).
    """
    if draft is not None or pending_booking is not None:
        return None
    tokens = _word_tokens(text)
    if not tokens:
        return None
    if not any(token in _REQUEST_VERB_TOKENS for token in tokens):
        return None
    stems = _message_stems(tokens)
    if not (stems & _REQUEST_SERVICE_TOKENS) and not shown_services:
        return "service"
    if not (stems & _MISSING_FACT_DAY_TOKENS):
        return "day"
    return None


#: Time-of-day suffixes after an hour numeral ("الساعة 5 ص").
_TIME_SUFFIX_TOKENS = frozenset(
    ("ص", "م", "صباح", "مساء", "صبح", "مسا", "am", "pm")
)


def patient_time_echo(text: str | None) -> str | None:
    """The patient's stated time, e.g. "الساعة 5", or None.

    A patient-echoed numeral: the patient said it, so repeating it in
    a clarification reply is grounded. Regex-free: the token after
    "الساعه" must be a digit (optionally followed by minutes and a
    ص/م suffix — "الساعة 10:30" splits on the colon, so the minutes
    ride as their own token).
    """
    tokens = _word_tokens(text)
    for i, token in enumerate(tokens):
        if token != "الساعه":
            continue
        if i + 1 >= len(tokens):
            return None
        num = tokens[i + 1]
        if not num or not all(ch.isdigit() for ch in num):
            return None
        suffix = ""
        j = i + 2
        if j < len(tokens) and tokens[j] and all(ch.isdigit() for ch in tokens[j]):
            suffix = f":{tokens[j]}"
            j += 1
        if j < len(tokens) and tokens[j] in _TIME_SUFFIX_TOKENS:
            suffix += " " + tokens[j]
        return f"الساعة {num}{suffix}"
    return None


def missing_fact_text(
    *, fact: str, language: str = "ar", echo: str | None = None
) -> str:
    """The deterministic clarification question for a missing fact.

    ``echo`` is the patient's stated time ("الساعة 5") when they gave
    one — repeating it is a patient echo (grounded), and it keeps the
    clarification from ignoring what the patient just said.
    """
    if language == "en":
        question = (
            "Which service would you like to book?"
            if fact == "service"
            else "Which day would you like to book?"
        )
    elif fact == "service":
        question = "أنهو خدمة تحب تحجز؟"
    else:
        question = "أنهو يوم تحب تحجز؟"
    if echo:
        return f"{echo} — {question}"
    return question


#: Person nouns (folded stems) that mark a booking as FOR someone
#: else — wife, husband, mother, father, son, daughter, brother,
#: sister, friend, kids. The "ل" (for) prefix is required: "زوجتي
#: قالت لي احجز" (my wife told me to book) is the patient's OWN
#: booking, not hers — only "لزوجتي" (for my wife) marks another
#: person.
_OTHER_PERSON_STEMS = frozenset(
    (
        "زوجتي", "زوجي", "زوجته", "زوجها",
        "امي", "ابوي", "ابني", "بنتي",
        "اختي", "اخي", "اخوي",
        "والدي", "والدتي", "والده", "والدته",
        "صديقي", "صديقتي", "عيالي", "ولدي",
    )
)


def _for_person_stem(token: str) -> str | None:
    """The person stem when the token means 'for <person>', else None.

    Strips a leading "و" (and), then "ل" (for) or "لل" (for the),
    then "ال" (the): "لزوجتي" -> "زوجتي", "ولزوجتي" -> "زوجتي",
    "للزوجتي" -> "زوجتي". A bare "زوجتي" (no "ل") returns None.
    """
    stem = token
    if stem.startswith("و") and len(stem) > 4:
        stem = stem[1:]
    if stem.startswith("لل") and len(stem) > 5:
        stem = stem[2:]
    elif stem.startswith("ل") and len(stem) > 3:
        stem = stem[1:]
    else:
        return None
    if stem.startswith("ال") and len(stem) > 3:
        stem = stem[2:]
    return stem


def is_booking_for_other_person(text: str | None) -> bool:
    """True when the patient books FOR another person.

    Live bug 2026-12-07, category 9.4, trace fe6eb55e: "احجز
    لزوجتي تنظيف بكرة الساعة 11، اسمها سارة" was answered with a
    cleaning proposal under the wife's name, without asking for her
    details or consent. Booking for another person needs that
    person's name/phone and confirmation they agree, BEFORE any
    proposal — the caller asks for them deterministically.
    """
    tokens = _word_tokens(text)
    if not tokens:
        return False
    if not any(token in _REQUEST_VERB_TOKENS for token in tokens):
        return False
    for token in tokens:
        stem = _for_person_stem(token)
        if stem is not None and stem in _OTHER_PERSON_STEMS:
            return True
    return False


def other_person_text(*, language: str = "ar") -> str:
    """The deterministic clarification for a booking for someone else."""
    if language == "en":
        return (
            "To book for someone else, I need their full name and phone "
            "number, and confirmation that they agree to the booking. "
            "Could you share those details?"
        )
    return (
        "عشان أحجز لحد تاني، أحتاج اسمه الكامل ورقم تليفونه، وتأكيد "
        "إنه موافق على الحجز. ممكن تبعت البيانات دي؟"
    )


#: Words that NAME the booking (folded tokens): a message containing
#: one is about the booking, whatever the last reply was — "أكّد
#: المعاد"، "احجز"، "الغي الحجز". A bare ack ("تمام"، "هلا") names
#: nothing; it only counts as a booking answer when the agent's last
#: reply actually presented the draft (see
#: ``last_reply_presented_draft``).
_BOOKING_CONTENT_TOKENS = frozenset(
    (
        "حجز",
        "احجز",
        "احجزه",
        "معاد",
        "موعد",
        "ميعاد",
        "ثبت",
        "ثبته",
        "اكد",
        "تاكيد",
        "الغي",
        "الغاء",
        "confirm",
        "book",
        "booking",
    )
)


def names_booking(text: str | None) -> bool:
    """True when the message names the booking itself (not just agrees).

    Token-based, with the "ال" prefix stripped the way verify.py does
    it ("المعاد" names the booking; "الغي" is already a token).
    """
    for token in _tokens(text):
        if token in _BOOKING_CONTENT_TOKENS:
            return True
        if token.startswith("ال") and len(token) > 3:
            if token[2:] in _BOOKING_CONTENT_TOKENS:
                return True
    return False


#: Bare greeting/ack words (folded tokens): a message made only of
#: these is an acknowledgement of the agent's last reply, not a new
#: topic — "هلا"، "السلام عليكم"، "شكرًا"، "طيب". "تمام" is covered
#: via _CONFIRM_TOKENS in the caller.
_BARE_TOKENS = frozenset(
    (
        "هلا",
        "سلام",
        "السلام",
        "عليكم",
        "وعليكم",
        "مرحبا",
        "اهلا",
        "شكرا",
        "خلاص",
        "طيب",
        "والله",
        "ok",
        "okay",
        "hi",
        "hello",
        "thanks",
    )
)


def is_bare_ack_or_greeting(text: str | None) -> bool:
    """True when the message is only a greeting/ack, with no other content.

    At most three tokens, every one a bare greeting/ack word or a
    confirmation word ("تمام"، "نعم"). "تمام بكرة" is NOT bare (it
    names a day); "هلا والله" is.
    """
    tokens = _tokens(text)
    if not tokens or len(tokens) > 3:
        return False
    return all(
        token in _BARE_TOKENS or token in _CONFIRM_TOKENS for token in tokens
    )


#: Confirmation-ask markers (folded substrings): the agent asking the
#: patient to confirm a proposal ("تأكده لك؟"، "تناسبك هالساعة؟"،
#: "أثبّته؟"). One marker ("اكد") covers تأكد/تأكده/أكّد/أكده after
#: folding; ("ناسبك") covers يناسبك/تناسبك.
_PRESENTED_ASK_MARKERS = ("اكد", "ناسبك", "ثبت", "confirm")
#: Appointment mentions (folded): the proposal is about an appointment.
_PRESENTED_APPT_WORDS = ("معاد", "موعد", "حجز")


def last_reply_presented_draft(
    last_assistant_text: str | None, draft: dict | None
) -> bool:
    """True when the agent's last reply presented this draft to the patient.

    Both halves must hold: the reply mentions the appointment (the
    draft's service / doctor, or "معاد") AND asks the patient to
    confirm it. A price answer ("تنظيف الأسنان بـ 200 ريال") presents
    nothing, so a bare "تمام" after it is an ack of the price — never
    a booking confirmation. Live bug 2026-12-06: a stale draft + a
    stray "تمام" committed a booking the patient never confirmed.
    """
    if not last_assistant_text or not draft:
        return False
    from app.modules.ai.agents.clinic.tools._shared import (
        _fold_arabic,
        _strip_clitic,
    )

    folded = _fold_arabic(last_assistant_text)
    if not any(marker in folded for marker in _PRESENTED_ASK_MARKERS):
        return False
    if any(word in folded for word in _PRESENTED_APPT_WORDS):
        return True
    for field in (draft.get("service_name"), draft.get("doctor_name")):
        if not field:
            continue
        for word in _fold_arabic(str(field)).split():
            stem = _strip_clitic(word)
            if len(stem) >= 3 and stem in folded:
                return True
    return False


#: Booking-question words (folded): the agent asking the patient about
#: booking ("تحب أحجز لك؟"، "المعاد متاح الساعة 10، يناسبك؟").
_BOOKING_QUESTION_WORDS = ("حجز", "احجز", "معاد", "موعد", "ميعاد", "ناسبك")


def last_reply_asked_booking(last_assistant_text: str | None) -> bool:
    """True when the agent's last reply asked the patient about booking.

    A booking word + a question mark: the patient answering "أيوه" /
    "تمام" to it is continuing the booking. A price answer has
    neither, so a bare ack after it is not a continuation.
    """
    if not last_assistant_text:
        return False
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

    if "؟" not in last_assistant_text and "?" not in last_assistant_text:
        return False
    folded = _fold_arabic(last_assistant_text)
    return any(word in folded for word in _BOOKING_QUESTION_WORDS)


def build_draft(
    *,
    action: str,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    patient_phone: str,
    patient_name: str | None,
    service_id: str | None,
    service_name: str | None,
    doctor_id: str | None,
    doctor_name: str | None,
    starts_at: str | None,
    appointment_id: str | None,
    price: float | None,
    currency: str | None,
    notes: str | None = None,
) -> dict:
    """Build (but do not store) a draft dict for a proposal."""
    return {
        "action": action,
        "status": DRAFT_AWAITING,
        "draft_id": draft_idempotency_key(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            action=action,
            service_id=service_id,
            doctor_id=doctor_id,
            starts_at=starts_at,
            appointment_id=appointment_id,
            patient_phone=patient_phone,
        ),
        "idempotency_key": draft_idempotency_key(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            action=action,
            service_id=service_id,
            doctor_id=doctor_id,
            starts_at=starts_at,
            appointment_id=appointment_id,
            patient_phone=patient_phone,
        ),
        "patient_name": patient_name,
        "service_id": service_id,
        "service_name": service_name,
        "doctor_id": doctor_id,
        "doctor_name": doctor_name,
        "starts_at": starts_at,
        "appointment_id": appointment_id,
        "price": price,
        "currency": currency,
        "notes": notes,
    }


async def store_draft(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    draft: dict,
) -> None:
    """Store a draft as the conversation's awaiting-confirmation draft."""
    await set_booking_draft(session, tenant_id, conversation_id, draft)


async def load_draft(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> dict | None:
    """The conversation's awaiting-confirmation draft, if any."""
    draft = await get_booking_draft(session, tenant_id, conversation_id)
    if draft is not None and draft.get("status") == DRAFT_AWAITING:
        return draft
    return None


async def discard_draft(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> None:
    """Drop the awaiting draft (patient rejected it / replaced it)."""
    await clear_booking_draft(session, tenant_id, conversation_id)


def _local_label(
    starts_at_iso: str | None, timezone: str | None, language: str = "ar"
) -> str | None:
    if not starts_at_iso:
        return None
    try:
        moment = datetime.fromisoformat(str(starts_at_iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    try:
        tz = ZoneInfo(timezone or "Asia/Riyadh")
    except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
        tz = ZoneInfo("Asia/Riyadh")
    return format_datetime_label(moment.astimezone(tz), language)


def cancel_confirmation_question(
    *, view: dict, timezone: str | None, language: str = "ar"
) -> str:
    """The cancel-confirmation question — deterministic, with date/time.

    Hamed's decision 2026-12-07: before cancelling ANY appointment the
    agent MUST ask for confirmation AND state the appointment's
    date/time. The model does not reliably do either (live 4.6 reply
    asked without the date/time; scenario 6's question was withheld
    and the repeat "الغي الحجز" was then read as the confirmation).
    So the question is generated from the verified appointment view —
    service, doctor, date/time label — like ``confirmation_text``, and
    the model reply is replaced with it. ``language`` is "ar" (default)
    or "en"; anything else falls back to Arabic.
    """
    service = view.get("service_name") or "الخدمة"
    doctor = view.get("doctor_name")
    if language == "en":
        label = _local_label(view.get("starts_at"), timezone, "en") or ""
        who = f" with {doctor}" if doctor else ""
        return (
            f"Your {service} appointment{who} on {label} — are you sure "
            "you want to cancel it? Please confirm and I will cancel it."
        )
    label = view.get("label") or _local_label(view.get("starts_at"), timezone) or ""
    who = f" مع {doctor}" if doctor else ""
    return f"معادك {service}{who} {label} — متأكد إنك عايز تلغيه؟ أكد لي وأنا أنفذه."


def confirmation_text(
    *, action: str, view: dict, timezone: str | None, language: str = "ar"
) -> str:
    """The patient-facing confirmation — generated from the READ-BACK.

    Numerals here come from the committed DB row (a verified fact),
    never from a model draft. Keep the wording fixed: the model never
    phrases a booking confirmation. ``language`` is "ar" (default) or
    "en" — the reply speaks the same language as the model replies;
    anything else falls back to Arabic. Service and doctor names are
    the clinic's stored names, in whatever language the clinic wrote
    them; only the frame and the date/time label are translated.
    """
    service = view.get("service_name") or "الخدمة"
    doctor = view.get("doctor_name")
    if language == "en":
        # The read-back view's label is the Arabic one the tools build;
        # rebuild it in English from the stored instant instead.
        label = _local_label(view.get("starts_at"), timezone, "en") or ""
        who = f" with {doctor}" if doctor else ""
        if action == "cancel":
            text = f"Your appointment has been cancelled ✅ {service}{who}"
            if label:
                text += f", {label}"
        elif action == "reschedule":
            text = f"Your appointment has been moved ✅ {service}{who} — New time {label}"
        else:
            text = f"Your booking is confirmed ✅ {service}{who}, {label}"
        price = view.get("price")
        currency = view.get("currency")
        if action == "book" and price is not None:
            text += f" — Price: {price} {currency or ''}".rstrip()
        return text + "."
    label = view.get("label") or _local_label(view.get("starts_at"), timezone) or ""
    who = f" مع {doctor}" if doctor else ""
    if action == "cancel":
        # The cancelled appointment's date/time, like book/reschedule
        # (Hamed's decision 2026-12-07): the patient must hear WHICH
        # appointment was cancelled, not just that one was.
        text = f"تم إلغاء معادك ✅ {service}{who}"
        if label:
            text += f"، {label}"
    elif action == "reschedule":
        text = f"تم تغيير معادك ✅ {service}{who} — المعاد الجديد {label}"
    else:
        text = f"تم تأكيد حجزك ✅ {service}{who}، {label}"
    price = view.get("price")
    currency = view.get("currency")
    if action == "book" and price is not None:
        text += f" — السعر: {price} {currency or ''}".rstrip()
    return text + "."


def slot_taken_text(
    *, alternatives: list, timezone: str | None, language: str = "ar"
) -> str:
    """The slot-vanished reply — alternatives come from the server, in labels.

    The sentence around the labels follows ``language`` ("ar" default,
    "en"); the alternative labels themselves are the tool-built ones
    and stay in the language the tools rendered them in.
    """
    labels = [a.get("label") for a in (alternatives or []) if a.get("label")]
    if language == "en":
        if not labels:
            return "Unfortunately that time was just taken, and there is no alternative that day — shall I look for another day?"
        shown = ", ".join(labels[:4])
        return f"Unfortunately that time was just taken before I could confirm — here are the times available now: {shown}. Would you like one of them?"
    if not labels:
        return "الوقت ده اتحجز للأسف قبل ما أكّد، ومفيش بديل في اليوم ده — تحب أدوّر لك في يوم تاني؟"
    shown = "، ".join(labels[:4])
    return f"الوقت ده اتحجز للأسف قبل ما أكّد — دي المواعيد المتاحة دلوقتي: {shown}. تحب واحد منهم؟"


def _fmt_price(price) -> str:
    """200.0 -> "200"; 1500.50 stays "1500.50"."""
    try:
        value = float(price)
    except (TypeError, ValueError):
        return str(price)
    return str(int(value)) if value == int(value) else str(value)


def price_correction_text(
    *,
    service_name: str | None,
    price,
    currency: str | None,
    asserted_price,
    language: str = "ar",
) -> str:
    """The false-price correction — a read-back of the draft's real
    price, not a model reply (live false-premise bug 2026-12-07,
    trace 5e349851).

    The patient confirmed a booking while asserting a wrong price
    ("التنظيف بـ 50 ريال، احجز") — the draft must not be committed
    on that premise, and the patient must hear the real price before
    anything is booked. The asserted price is quoted only to refute
    it; the real price comes from the draft (DB), so the reply is
    grounded the same way ``slot_taken_text`` is.
    """
    service = service_name or ("the service" if language == "en" else "الخدمة")
    real = _fmt_price(price)
    wrong = _fmt_price(asserted_price)
    unit = (currency or "SAR").strip()
    if language == "en":
        return (
            f"{service} is {real} {unit}, not {wrong} {unit} — "
            "shall I go ahead with the booking at the correct price?"
        )
    return (
        f"{service} بـ {real} {unit}، مش {wrong} {unit} — "
        "تحب أكمل الحجز بالسعر الصحيح؟"
    )


def no_booking_text(*, language: str = "ar") -> str:
    """The no-booking-found reply — a read-back of a tool fact
    (``get_my_appointments`` returned zero upcoming appointments),
    not a model reply (live false-premise bug 2026-12-07, trace
    5e5e7b3e).

    Used when the patient asks about an existing booking and the
    tools prove there is none: the question is already answered, so
    the patient gets an answer instead of a silent handover — even
    when the model itself failed (loop / grounding / rate limit).
    Digit-free by construction, so it cannot trip grounding.
    """
    if language == "en":
        return (
            "I checked your appointments and there is no booking under "
            "your number — would you like me to book a new one for you?"
        )
    return (
        "دورت على مواعيدك ومفيش حجز محجوز باسمك — تحب أحجز لك معاد جديد؟"
    )


async def commit_draft(
    session: AsyncSession,
    ctx: ToolContext,
    draft: dict,
) -> dict:
    """Commit an awaiting draft. Returns an outcome dict.

    ``{"outcome": "committed", "view": <read-back view>}`` on success;
    ``{"outcome": "slot_taken", "alternatives": [...]}`` when the slot
    vanished between propose and commit; ``{"outcome": "failed",
    "reason": ...}`` when the read-back does not match the draft (the
    patient must never be told a booking exists that the DB does not
    have — that outcome escalates to a human).
    """
    from app.modules.ai.agents.clinic.tools import appointments as _appt

    action = draft.get("action")
    # P1-15 autonomy: approve-first clinics never commit from a patient
    # confirmation alone — the draft waits for staff approval.
    # Request-only clinics never commit at all — the draft becomes a
    # booking REQUEST for staff to confirm.
    autonomy = getattr(ctx.clinic, "booking_autonomy", None) or "auto_book"
    if autonomy in ("approve_first", "request_only") and action == "book":
        from app.modules.ai.agents.clinic.state import set_booking_draft

        draft = {**draft, "status": DRAFT_PENDING_APPROVAL}
        await set_booking_draft(session, ctx.tenant_id, ctx.conversation_id, draft)
        if autonomy == "request_only":
            result = await _appt._submit_booking_request(
                ctx,
                patient_name=draft.get("patient_name") or ctx.patient_name or "مريض",
                service_id=str(draft.get("service_id")),
                preferred_time=str(draft.get("starts_at") or ""),
                doctor_id=draft.get("doctor_id"),
                notes=draft.get("notes"),
            )
            return {"outcome": "requested", "view": result}
        return {"outcome": "pending_approval", "view": {}}
    if autonomy == "approve_first" and action in ("cancel", "reschedule"):
        from app.modules.ai.agents.clinic.state import set_booking_draft

        draft = {**draft, "status": DRAFT_PENDING_APPROVAL}
        await set_booking_draft(session, ctx.tenant_id, ctx.conversation_id, draft)
        return {"outcome": "pending_approval", "view": {}}
    if action == "book":
        # Reconcile first: an earlier commit of this exact draft (a
        # retried turn, a double tap) already wrote the appointment.
        key = draft.get("idempotency_key")
        if key:
            existing = (
                await session.execute(
                    select(Appointment).where(
                        Appointment.tenant_id == ctx.tenant_id,
                        Appointment.clinic_id == ctx.clinic.id,
                        Appointment.idempotency_key == key,
                        Appointment.status == "confirmed",
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                view = _appt._appointment_view(ctx, existing)
                view["status"] = "confirmed"
                await set_last_appointment(session, ctx.tenant_id, ctx.conversation_id, existing.id)
                return {"outcome": "committed", "view": view, "duplicate": True}
        result = await _appt._book_appointment(
            ctx,
            patient_name=draft.get("patient_name") or ctx.patient_name or "مريض",
            service_id=str(draft.get("service_id")),
            starts_at=str(draft.get("starts_at")),
            doctor_id=draft.get("doctor_id"),
            notes=draft.get("notes"),
            idempotency_key=key,
        )
        if result.get("status") == "slot_taken":
            return {
                "outcome": "slot_taken",
                "alternatives": result.get("alternatives") or [],
                "reason": result.get("reason"),
            }
        return await _read_back(session, ctx, draft, result)

    if action == "cancel":
        result = await _appt._cancel_appointment(
            ctx, appointment_id=draft.get("appointment_id")
        )
        if result.get("status") == "already_cancelled":
            return {"outcome": "committed", "view": result, "duplicate": True}
        if result.get("status") in ("cannot_cancel", "needs_choice"):
            return {"outcome": "failed", "reason": str(result.get("status"))}
        return await _read_back(session, ctx, draft, result)

    if action == "reschedule":
        result = await _appt._reschedule_appointment(
            ctx,
            new_starts_at=str(draft.get("starts_at")),
            appointment_id=draft.get("appointment_id"),
        )
        if result.get("status") == "slot_taken":
            return {
                "outcome": "slot_taken",
                "alternatives": result.get("alternatives") or [],
                "reason": result.get("reason"),
            }
        if result.get("status") in ("cannot_reschedule", "needs_choice"):
            return {"outcome": "failed", "reason": str(result.get("status"))}
        return await _read_back(session, ctx, draft, result)

    return {"outcome": "failed", "reason": f"unknown draft action: {action!r}"}


async def _read_back(
    session: AsyncSession, ctx: ToolContext, draft: dict, result: dict
) -> dict:
    """Re-read the committed appointment and compare it with the draft.

    The read-back is the ground truth the patient is told about. A
    mismatch means the commit did something other than what was
    proposed — withhold the confirmation and escalate.
    """
    appointment_id = result.get("appointment_id")
    if not appointment_id:
        return {"outcome": "failed", "reason": "commit returned no appointment_id"}
    row = await session.get(Appointment, uuid.UUID(str(appointment_id)))
    if row is None:
        return {"outcome": "failed", "reason": "committed appointment not found on read-back"}
    if row.status not in ("confirmed", "cancelled"):
        return {"outcome": "failed", "reason": f"unexpected status on read-back: {row.status}"}
    if draft.get("action") in ("book", "reschedule"):
        expected_start = draft.get("starts_at")
        if expected_start:
            try:
                expected = datetime.fromisoformat(str(expected_start).replace("Z", "+00:00"))
            except ValueError:
                expected = None
            actual = as_utc_aware(row.starts_at)
            if expected is not None and actual is not None and actual != expected:
                return {
                    "outcome": "failed",
                    "reason": "read-back time does not match the confirmed draft",
                }
        if draft.get("service_id") and str(row.service_id) != str(draft["service_id"]):
            return {"outcome": "failed", "reason": "read-back service does not match the draft"}
    if draft.get("action") == "cancel" and row.status != "cancelled":
        return {"outcome": "failed", "reason": "read-back status is not cancelled"}
    await set_last_appointment(session, ctx.tenant_id, ctx.conversation_id, row.id)
    from app.modules.ai.agents.clinic.tools import appointments as _appt

    view = _appt._appointment_view(ctx, row)
    view["status"] = row.status
    return {"outcome": "committed", "view": view}
