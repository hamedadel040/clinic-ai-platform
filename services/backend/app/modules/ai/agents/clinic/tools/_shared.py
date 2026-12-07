"""Helpers every clinic tool shares.

Split of the store agent's ``tools/_shared.py`` (strict args, money,
bound ids) plus the Arabic text machinery the store agent proved out
(hamza folding, clitic stripping, word arms) and the date labels that
keep ISO dates out of quotable facts.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.models import Clinic


def _parse_bound_id(raw: object) -> uuid.UUID | None:
    """Parse a server-side id from the context; malformed is a tool error."""
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise DomainError("bound id is not a valid uuid") from exc


def _money(value) -> str | None:
    """Money is Decimal(Numeric(14,2)) — serialized exactly, never as float."""
    return None if value is None else str(value)


def as_utc_aware(moment):
    """Treat a naive datetime read back from SQLite as UTC.

    SQLite has no timezone-aware storage: ``DateTime(timezone=True)``
    values come back naive. This assembly always writes UTC, so a naive
    value read back IS UTC — normalize it at the boundary instead of
    comparing naive with aware (which raises ``TypeError``).
    """
    from datetime import UTC

    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


class _StrictArgs(BaseModel):
    """Base of every clinic tool's arguments.

    An argument the tool does not declare is an error, not something to drop:
    the model cannot slip an id past a handler that never asked for it, and
    the generated JSON schema carries ``additionalProperties: false`` without
    depending on a provider's ``strict`` mode.
    """

    model_config = ConfigDict(extra="forbid")


@dataclass
class ToolContext:
    """Server-bound context every tool call runs in.

    The patient identity (phone) and the clinic come from the server, never
    from the model — a tool never trusts a phone number or tenant id the
    model invented.
    """

    session: AsyncSession
    tenant_id: uuid.UUID
    clinic: Clinic
    conversation_id: uuid.UUID
    patient_phone: str
    patient_name: str | None = None
    # Channel the turn arrived on (P1-11): job enqueueing is
    # channel-aware — simulator/chat turns ("chat"/"simulator") must
    # not enqueue real WhatsApp jobs. None = unknown/legacy caller,
    # treated as WhatsApp (the manual/dashboard path).
    channel: str | None = None
    # The caller already told the patient (turn reply) — do not also
    # enqueue a confirmation job for the same booking (P1-11 dedupe).
    already_confirmed: bool = False
    # Weekday word the patient used this turn, resolved in code
    # (P1-4): propose tools reject a starts_at on the wrong weekday.
    weekday_word: int | None = None
    # The patient's raw text this turn (for the weekday check).
    patient_text: str | None = None

    @property
    def show_prices(self) -> bool:
        return bool(self.clinic.show_prices)

    @property
    def handoff_enabled(self) -> bool:
        return bool(self.clinic.handoff_enabled)


def _is_word_char(ch: str) -> bool:
    """One ``\\w`` character: a Unicode letter/digit, or underscore.

    Plain replacement for the ``re`` word-character class — ``\\w`` in
    Python matches exactly ``str.isalnum()`` plus ``_``.
    """
    return ch.isalnum() or ch == "_"


def _word_boundary_before(text: str, index: int) -> bool:
    """True when a word match starting at ``index`` has a ``\\b`` on its left."""
    return index == 0 or not _is_word_char(text[index - 1])


def _word_boundary_after(text: str, index: int) -> bool:
    """True when a word match ending at ``index`` (exclusive) has a ``\\b`` on its right."""
    return index >= len(text) or not _is_word_char(text[index])


def _collapse_repeated_runs(text_: str) -> str:
    """Collapse runs of 3+ identical characters to one; doubles stay.

    Plain replacement for the old ``(.)\\1{2,}`` substitution (DOTALL, so
    newlines counted as run characters too):
    the old pattern matched every character (DOTALL), so newlines count
    as run characters here too — every character is treated uniformly.
    """
    parts: list[str] = []
    run_char = ""
    run_len = 0
    for ch in text_:
        if ch == run_char:
            run_len += 1
        else:
            if run_len:
                parts.append(run_char if run_len >= 3 else run_char * run_len)
            run_char = ch
            run_len = 1
    if run_len:
        parts.append(run_char if run_len >= 3 else run_char * run_len)
    return "".join(parts)


def _fold_arabic(text_: str) -> str:
    """Fold the spellings Egyptian patients vary freely, on BOTH sides.

    Hamza forms (أ إ آ) -> ا, ى -> ي, ة -> ه, and diacritics dropped, so
    "فينير" / "الفينير" / "فينيرز" compare equal. Applied to the patient's
    words and to the stored text, so the two sides always agree.

    Elongation (live bug 2026-12-07, category 4.4): patients stretch
    words for emphasis — "ابييي احجززز تنظيييف بكرةةةة". A run of the
    SAME character three or more times collapses to one ("تنظيييف" ->
    "تنظيف", "بكرةةةة" -> "بكره", "soooo" -> "so"), so the stretched
    word matches its base form in token checks and service matching.
    Two-letter runs are untouched ("book", "اللّه") — only the
    emphatic 3+ stretch folds, and no natural Arabic word has three
    identical letters in a row.
    """
    table = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})
    folded = "".join(ch for ch in text_.translate(table) if not ("\u064b" <= ch <= "\u0652"))
    return _collapse_repeated_runs(folded)


def _strip_clitic(word: str) -> str:
    """Drop a conjunction/preposition glued to the front of a word.

    Egyptian writing glues them on ("والحشو", "بالليزر"), so the bare word
    never matches the stored one. Deliberately CONSERVATIVE: only the
    unambiguous forms go (وال / بال / فال / كال / لل / و), and only when a
    real stem of 3+ letters remains.
    """
    for prefix in ("وبال", "وال", "بال", "فال", "كال", "لل", "و"):
        if word.startswith(prefix) and len(word) - len(prefix) >= 3:
            return word[len(prefix) :]
    return word


def _word_arms(word: str) -> list[str]:
    """Match forms for one (already folded) word.

    The raw word; without a leading definite article ("الحشو" -> "حشو");
    without a trailing possessive/plural ("حشوتي" / "حشوات" -> "حشو"); and
    both together. A stem under three letters is dropped.
    """
    forms = {word}
    if word.startswith("ال") and len(word) > 4:
        forms.add(word[2:])
    for form in list(forms):
        for suffix in ("ي", "ك", "ه", "ها", "هم", "نا", "ات", "ين", "ون"):
            if form.endswith(suffix) and len(form) - len(suffix) >= 3:
                forms.add(form[: -len(suffix)])
    return [f for f in dict.fromkeys(forms) if len(f) >= 3 or f == word]


#: Western digits ON PURPOSE: grounding folds Arabic-Indic digits in the
#: REPLY, but matches FACT strings verbatim — an Arabic-Indic label would
#: never ground the numeral the model writes.
_ARABIC_MONTHS = {
    1: "يناير",
    2: "فبراير",
    3: "مارس",
    4: "أبريل",
    5: "مايو",
    6: "يونيو",
    7: "يوليو",
    8: "أغسطس",
    9: "سبتمبر",
    10: "أكتوبر",
    11: "نوفمبر",
    12: "ديسمبر",
}

_ARABIC_WEEKDAYS = {
    0: "الاثنين",
    1: "الثلاثاء",
    2: "الاربعاء",
    3: "الخميس",
    4: "الجمعة",
    5: "السبت",
    6: "الاحد",
}


_ENGLISH_MONTHS = {
    1: "January",
    2: "February",
    3: "March",
    4: "April",
    5: "May",
    6: "June",
    7: "July",
    8: "August",
    9: "September",
    10: "October",
    11: "November",
    12: "December",
}

_ENGLISH_WEEKDAYS = {
    0: "Monday",
    1: "Tuesday",
    2: "Wednesday",
    3: "Thursday",
    4: "Friday",
    5: "Saturday",
    6: "Sunday",
}


def format_date_label(moment, language: str = "ar") -> str:
    """Ready-to-say date label with Western digits ("السبت 6 ديسمبر 2026").

    ISO dates are NOT quotable facts (the ledger excludes them), so tools
    phrase dates themselves and the model only repeats the label.
    ``language`` is "ar" (default) or "en" — the label speaks the same
    language as the patient is served in; anything else falls back to
    Arabic.
    """
    if language == "en":
        return (
            f"{_ENGLISH_WEEKDAYS[moment.weekday()]}, "
            f"{moment.day} {_ENGLISH_MONTHS[moment.month]} {moment.year}"
        )
    return (
        f"{_ARABIC_WEEKDAYS[moment.weekday()]} "
        f"{moment.day} {_ARABIC_MONTHS[moment.month]} {moment.year}"
    )


def format_time_label(moment, language: str = "ar") -> str:
    """Ready-to-say time label ("5:00 م")."""
    hour = moment.hour
    hour12 = hour % 12 or 12
    if language == "en":
        suffix = "AM" if hour < 12 else "PM"
        return f"{hour12}:{moment.minute:02d} {suffix}"
    suffix = "ص" if hour < 12 else "م"
    return f"{hour12}:{moment.minute:02d} {suffix}"


def format_datetime_label(moment, language: str = "ar") -> str:
    """Ready-to-say date+time label ("السبت 6 ديسمبر 2026، الساعة 5:00 م")."""
    if language == "en":
        return f"{format_date_label(moment, 'en')}, {format_time_label(moment, 'en')}"
    return f"{format_date_label(moment)}، الساعة {format_time_label(moment)}"
