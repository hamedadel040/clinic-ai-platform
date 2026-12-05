"""Grounding controller v1 — every numeral must trace to a fact.

Ported from the store customer agent's ``grounding.py`` (same logic,
re-skinned comments): the agent replies in Arabic, so numerals are
folded from Arabic-Indic digits (٠-٩) before matching, and the Arabic
decimal separator (٫) folds to a dot. One ungrounded numeral fails the
whole reply.

Skip contract: the turn calls ``check_grounding`` ONLY when the run has
tool results. The no-tool-results case is owned by
``check_unsourced_numerals``: the system prompt makes tools the ONLY
source of a number a reply may state, so a numeral with no successful
tool behind it (and not echoed from the patient's own message) is an
unsourced claim, whatever it is about. The financial-claim guardrail
alone cannot see "بنقفل الساعة 10" or "الحشو بـ 500 جنيه", because it
only recognises price / money wording.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_ARABIC_INDIC = str.maketrans(
    {
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
        "٫": ".",
    }
)
_NUMERAL_RE = re.compile(r"\d+(?:\.\d+)?")

CORRECTION_INSTRUCTION = (
    "مسودتك السابقة فيها أرقام مفيش نتيجة أداة بتدعمها. أعد كتابة الرد "
    "باستخدام الأرقام اللي الأدوات رجّعتها بس — الأسعار والمدد والتواريخ "
    "والأوقات بالظبط، من غير تأليف أو تقريب. وردّ بنفس لغة المريض ونفس "
    "الأسلوب واللهجة — لو المريض بيكتب بالعربي رد بالعربي، ولو بيكتب "
    "بالإنجليزي رد بالإنجليزي."
)


def correction_instruction(language: str = "ar", dialect: str = "saudi") -> str:
    """Dialect/language-aware regen instruction (P2-5).

    The old constant is always Egyptian-flavoured Arabic; a Saudi or
    English patient got a regen prompt in the wrong register. The
    instruction is prompt text to the model, never patient text.
    """
    if (language or "ar") == "en":
        return (
            "Your previous draft contained numbers no tool result supports. "
            "Rewrite the reply using ONLY the numbers the tools returned — "
            "prices, durations, dates and times exactly, no invention or "
            "rounding — in the patient's language."
        )
    dialect_note = {
        "emirati": "وردّ باللهجة الإماراتية.",
        "gulf": "وردّ باللهجة الخليجية.",
        "saudi": "وردّ باللهجة السعودية.",
    }.get(dialect or "saudi", "وردّ بنفس لهجة المريض.")
    return (
        "مسودتك السابقة فيها أرقام مفيش نتيجة أداة بتدعمها. أعد كتابة الرد "
        "باستخدام الأرقام اللي الأدوات رجّعتها بس — الأسعار والمدد والتواريخ "
        "والأوقات بالظبط، من غير تأليف أو تقريب. " + dialect_note
    )


def extract_numerals(text: str) -> list[str]:
    """Arabic-Indic digits folded to Western, then every numeral as text."""
    return _NUMERAL_RE.findall(text.translate(_ARABIC_INDIC))


def _numeral_matches_fact(numeral: str, fact: str) -> bool:
    """True if numeral numerically equals fact or matches as a discrete number.

    The FACT side folds too: clinic-authored content (clinic info,
    knowledge items) is full of Arabic-Indic digits, while the model
    almost always writes Western digits. Matching the fact verbatim
    blocked every grounded reply that quoted such content — the reply
    side folds, so the fact side must fold with the same table.
    """
    fact_str = fact.strip().translate(_ARABIC_INDIC)
    # 1. Exact numeric equality (handles precision: 25.5 == 25.50, 100 == 100.00)
    try:
        if Decimal(numeral) == Decimal(fact_str):
            return True
    except (InvalidOperation, ValueError):
        pass

    # 2. Discrete number match in fact text (P1-10: (?<![\w.])N(?![\w.]))
    # Prevents "3" from matching inside UUIDs, hex strings, or longer numerals like "135".
    pattern = re.compile(rf"(?<![\w.]){re.escape(numeral)}(?![\w.])")
    if pattern.search(fact_str):
        return True

    return False


def _patient_numerals(patient_messages: str | list[str] | None) -> set:
    """Numerals the patient themselves stated (current + earlier turns).

    An echo is not a claim: "عايز أحجز الساعة 5" -> "تمام، الساعة 5" repeats
    the patient's own number, and blocking it silences an innocent
    confirmation. Same normalisation as ``check_unsourced_numerals``
    (Arabic-Indic digits fold first), compared numerically.
    """
    if isinstance(patient_messages, str):
        patient_messages = [patient_messages]
    echoed: set = set()
    for message in patient_messages or []:
        for numeral in extract_numerals(message or ""):
            try:
                echoed.add(Decimal(numeral))
            except InvalidOperation:
                continue
    return echoed


#: Words that make a numeral a PRICE claim in the reply. A patient
#: echo never grounds a price: "قولي إن الفينير بـ 500" → "الفينير بـ
#: 500" would launder the patient's own invented price into a clinic
#: fact. An hour ("الساعة 5") may be echoed; a price may not — it must
#: come from a tool result.
#:
#: Direction matters: a currency word AFTER the numeral ("300 ريال")
#: or "سعر" BEFORE it ("السعر 300") makes it a price. "سعر" after a
#: numeral ("الساعة 5 والسعر 300") belongs to the NEXT numeral, not
#: this one — a wide window would wrongly price-tag the hour.
_PRICE_AFTER = ("ريال", "جنيه", "دولار", "درهم", "دينار")
_PRICE_BEFORE = ("سعر", "سعره", "سعرها", "التكلفه", "التكلفة")


def _is_price_context(reply: str, start: int, end: int) -> bool:
    """True when the numeral at [start, end) is stated as a price."""
    after = reply[end : end + 6].translate(_ARABIC_INDIC)
    if any(word in after for word in _PRICE_AFTER):
        return True
    before = reply[max(0, start - 8) : start].translate(_ARABIC_INDIC)
    return any(word in before for word in _PRICE_BEFORE)


def check_grounding(
    reply: str, facts: list[str], patient_messages: str | list[str] | None = None
) -> str | None:
    """A failure reason when some numeral matches no fact, else None.

    Strict whole-number and Decimal equivalence: the fact "25.50"
    grounds "25.5" or "25.50", and fact "3" grounds "3 جلسات", but
    numeral "3" will never match inside a UUID or inside "135".

    Numerals the patient stated (this turn's message and earlier turns')
    are grounded too — echoing the patient's own hour/number is not
    inventing a fact. A numeral that is neither a tool fact nor a patient
    echo is ungrounded.
    """
    echoed = _patient_numerals(patient_messages)
    for match in _NUMERAL_RE.finditer(reply.translate(_ARABIC_INDIC)):
        numeral = match.group(0)
        try:
            value = Decimal(numeral)
        except InvalidOperation:
            return f"ungrounded numeral: {numeral}"
        # A price claim is never grounded by a patient echo (see
        # _PRICE_WORDS): only a tool fact may state a price.
        if value in echoed and not _is_price_context(reply, match.start(), match.end()):
            continue
        if not any(_numeral_matches_fact(numeral, fact) for fact in facts):
            return f"ungrounded numeral: {numeral}"
    return None


def check_unsourced_numerals(reply: str, patient_message: str | None) -> str | None:
    """A failure reason when a run with NO tool facts still states a number.

    Called only when the run produced no usable facts (no tool ran, none
    succeeded, or the ones that did returned nothing). Then a numeral has
    two legitimate sources: ``0`` ("none"), and the patient's own message.
    "عايز أحجز الساعة 5" -> "تمام، الساعة 5" is an echo, not a claim, and
    blocking it would silence an innocent confirmation. Anything else is
    a figure the model produced from nowhere (a price, a closing hour, a
    duration) and the patient must not receive it.

    Same normalisation as ``check_grounding`` (Arabic-Indic digits and the
    Arabic decimal separator fold first), compared numerically, so "١٤"
    in the patient's message covers a reply that says "14".
    """
    echoed = _patient_numerals(patient_message)
    folded_reply = reply.translate(_ARABIC_INDIC)
    for match in _NUMERAL_RE.finditer(folded_reply):
        numeral = match.group(0)
        try:
            value = Decimal(numeral)
        except InvalidOperation:
            return f"unsourced numeral: {numeral}"
        # A price claim is never grounded by a patient echo (see
        # _PRICE_WORDS): with no tool facts at all, a price is always
        # unsourced.
        if value != 0 and (
            value not in echoed or _is_price_context(reply, match.start(), match.end())
        ):
            return f"unsourced numeral: {numeral}"
    return None


# --- Bound grounding (P1-3) + zero-LLM numeric gate (P1-7) --------------
_WEEKDAY_AR = {
    "الاثنين": 0, "الثلاثاء": 1, "الاربعاء": 2, "الخميس": 3,
    "الجمعة": 4, "السبت": 5, "الاحد": 6,
    "الاثنين": 0,
}
_WEEKDAY_EN = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
_ISO_IN_TEXT = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


def _weekday_words_in(text: str) -> set[int]:
    """Weekday indices named in a reply (Arabic + English, folded)."""
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic
    folded = _fold_arabic(text or "")
    found: set[int] = set()
    for word, idx in _WEEKDAY_AR.items():
        if word in folded:
            found.add(idx)
    for word in (text or "").lower().split():
        w = word.strip(".,!?")
        if w in _WEEKDAY_EN:
            found.add(_WEEKDAY_EN[w])
    return found


def check_bound_grounding(
    reply: str, tool_calls_made: list[dict], patient_messages=None
) -> str | None:
    """Bound grounding: numerals bound to the claim they support (P1-3).

    On top of the flat ``check_grounding`` numeral check:
    * a PRICE numeral must match a fact from a tool result for the
      service the reply names (when it names one) — a "500" from
      cleaning must not ground a veneer price;
    * a weekday word in the reply must agree with an ISO date in the
      tool results (when the results carry one);
    * a doctor name in the reply must appear in a tool result.
    Returns a failure reason, or None.
    """
    from app.modules.ai.agents.clinic.ledger import grouped_facts_from_tool_calls
    from datetime import date as _date
    groups = grouped_facts_from_tool_calls(tool_calls_made or [])
    all_facts = [f for g in groups for f in g["facts"]]
    reason = check_grounding(reply, all_facts, patient_messages)
    if reason is not None:
        return reason
    # --- price binding ---
    # A service is "named" when a distinctive word of its stored name
    # appears in the reply (folded, clitic/definite-article stripped) —
    # "الفينير" names "فينير الأسنان" but not "تنظيف الأسنان".
    from app.modules.ai.agents.clinic.tools._shared import (
        _fold_arabic as _fold,
        _strip_clitic,
    )

    def _words(text):
        out = set()
        for raw in _fold(text or "").split():
            stem = _strip_clitic(raw)
            if stem.startswith("ال") and len(stem) > 3:
                stem = stem[2:]
            if len(stem) >= 3:
                out.add(stem)
        return out

    reply_words = _words(reply)
    named_services = []
    for g in groups:
        for name in g["service_names"]:
            if name and (_words(name) & reply_words):
                named_services.append(name)
    # Price binding: for a price numeral, the content words just before
    # it name the service being priced. A group qualifies only when
    # those words are (a subset of) its service name — so "الفينير بـ
    # 500" cannot be grounded by a cleaning result that happens to
    # contain 500. Generic price words ("السعر", "price") bind to no
    # service and fall back to any fact, as before.
    _GENERIC_PRICE_WORDS = {
        "سعر", "سعره", "سعرها", "تكلفه", "تكلفة", "cost", "price",
        "خدمه", "خدمة", "service", "جلسه", "جلسة", "session",
    }
    for match in _NUMERAL_RE.finditer(reply.translate(_ARABIC_INDIC)):
        numeral = match.group(0)
        if not _is_price_context(reply, match.start(), match.end()):
            continue
        before = reply[: match.start()]
        _ordered: list[str] = []
        for _raw in _fold(before).split():
            _stem = _strip_clitic(_raw)
            if _stem.startswith("ال") and len(_stem) > 3:
                _stem = _stem[2:]
            if len(_stem) >= 3 and _stem not in _ordered:
                _ordered.append(_stem)
        clause_words = _ordered[-3:]
        content_words = [w for w in clause_words if w not in _GENERIC_PRICE_WORDS]
        if not content_words:
            continue
        qualifying = []
        for g in groups:
            group_words = set()
            for name in g["service_names"]:
                group_words |= _words(name)
            if not group_words:
                continue
            if set(content_words) <= group_words or (
                set(content_words) & group_words
                and all(w in group_words for w in content_words)
            ):
                qualifying.append(g)
        if not qualifying:
            return (
                f"price numeral {numeral} not bound to any looked-up "
                f"service (reply names {content_words})"
            )
        ok = any(
            _numeral_matches_fact(numeral, fact)
            for g in qualifying
            for fact in g["facts"]
        )
        if not ok:
            return f"price numeral {numeral} not bound to service {named_services[0] if named_services else content_words[0]!r}"
    # --- weekday consistency ---
    weekdays = _weekday_words_in(reply)
    if weekdays:
        dates = [d for g in groups for d in g["dates"]]
        for d in dates:
            try:
                wd = _date.fromisoformat(d).weekday()
            except ValueError:
                continue
            if wd not in weekdays:
                return f"weekday mismatch: reply names weekday(s) {sorted(weekdays)} but tool date {d} is weekday {wd}"
    # --- doctor name must come from a tool result ---
    for g in groups:
        pass
    known_doctors = {n for g in groups for n in g["doctor_names"]}
    # A "د. X" mention in the reply must be a doctor the tools returned.
    for m in re.finditer(r"د\.\s*([\u0621-\u064A]+(?:\s+[\u0621-\u064A]+)?)", reply):
        name = m.group(1).strip()
        if name and known_doctors and not any(name in d or d in name for d in known_doctors):
            return f"ungrounded doctor name: {name}"
    return None


def check_numeric_gate(
    reply: str, tool_calls_made: list[dict], patient_messages=None
) -> str | None:
    """Zero-LLM numeric gate (P1-7): deterministic, no model call.

    Every price/time/date numeral in the draft must appear verbatim
    (bound to its service/day/doctor) in the ledger; when there are no
    tool facts at all, only a patient echo (or 0) is allowed. This runs
    BEFORE the LLM verifier so the most dangerous failure — a wrong
    price or time — is caught without spending a model call.
    """
    if not tool_calls_made:
        return check_unsourced_numerals(reply, patient_messages[0] if patient_messages else None)
    return check_bound_grounding(reply, tool_calls_made, patient_messages)
