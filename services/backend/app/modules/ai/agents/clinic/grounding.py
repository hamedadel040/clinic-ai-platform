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


def compact_regen_messages(
    *,
    draft: str,
    reason: str,
    facts: list[str],
    user_message: str,
    language: str = "ar",
    dialect: str = "saudi",
) -> list[dict]:
    """The grounding-regen input, rebuilt compact (Bug 3, 2026-12-07).

    The old regen appended a generic correction line to the FULL thread
    (system prompt + history + prefetch + tool rounds, ~7-12k tokens)
    and re-sent all of it for a second model call — live trace
    154c0ad6 paid 7,836 ms for that call alone. Worse, the generic
    instruction never said WHAT was wrong: the model had to re-derive
    the offending numeral from the whole thread.

    The regen only needs four things: the failed draft, the grounding
    failure reason, the tool facts that may be quoted, and the
    patient's message (for tone). This rebuilds the input from just
    those — typically under 1k chars (~0.4k tokens), a ~95% cut — with
    the same dialect/language-aware correction instruction. The safety
    net is unchanged: the regen draft is re-checked by the coordinator
    afterwards, and a failed regen keeps the round-1 draft for the
    coordinator to withhold. Facts are capped so a huge tool result
    cannot blow the budget back up; the cap keeps the facts most
    likely to matter (they are short scalar strings — see
    ``ledger.facts_from_tool_calls``).
    """
    facts_text = "\n".join(f"- {fact}" for fact in (facts or []))
    if len(facts_text) > 1500:
        facts_text = facts_text[:1500] + "\n…"
    return [
        {
            "role": "system",
            "content": (
                "أنت موظف استقبال عيادة. "
                + correction_instruction(language, dialect)
            ),
        },
        {
            "role": "user",
            "content": (
                f"رسالة المريض:\n{user_message}\n\n"
                f"مسودتك المخالفة:\n{draft}\n\n"
                f"سبب المخالفة: {reason}\n\n"
                "الحقائق من الأدوات (الأرقام المسموح تستخدمها بس):\n"
                f"{facts_text or '- لا توجد حقائق رقمية — لا تذكر أي رقم.'}"
            ),
        },
    ]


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


def asserted_prices(text: str) -> list[Decimal]:
    """Numerals stated as prices in the text (a currency word after the
    numeral, or a price word before it).

    Used on the draft-commit path: a patient who confirms a booking
    while asserting a price ("التنظيف بـ 50 ريال، احجز") must have
    that price checked against the draft before anything is committed.
    """
    out: list[Decimal] = []
    folded = (text or "").translate(_ARABIC_INDIC)
    for match in _NUMERAL_RE.finditer(folded):
        if _is_price_context(text or "", match.start(), match.end()):
            try:
                out.append(Decimal(match.group(0)))
            except InvalidOperation:
                continue
    return out


#: Words that mark a numeral as quoted-to-refute, not asserted as a
#: price. A correction ("تنظيف الأسنان بـ 200 ريال مش 50 ريال") quotes
#: the patient's wrong number to refute it — that is not laundering it
#: into a clinic fact. Bare "صح" is deliberately NOT a marker: "صح،
#: الفينير بـ 500" agrees with the patient's number, it does not
#: correct it.
_CORRECTION_MARKERS = frozenset(
    {
        "مش",
        "مو",
        "ليس",
        "ليست",
        "غلط",
        "خطأ",
        "الصح",
        "الصحيح",
        "صحيح",
        "بدل",
        "وليس",
        "لكن",
        "لا",
        "not",
        "isn't",
        "isnt",
        "wrong",
        "correct",
        "instead",
    }
)


def _is_correction_echo(
    *,
    reply: str,
    start: int,
    end: int,
    value: Decimal,
    facts: list[str],
    echoed: set,
) -> bool:
    """True when the numeral at [start, end) is a patient echo quoted
    to refute it (live false-premise bug 2026-12-07, trace 5e5e7b3e).

    A correction must satisfy BOTH halves: a refutation marker sits
    next to the quoted number ("مش 50"، "ليس 50"، "الصح 200 مش 50"),
    AND the reply also states a tool-grounded number (the correct
    price). A bare denial with no correct number is not a correction,
    and a marker-less mention is an assertion — both still fail, so a
    patient-invented price can never be laundered into a clinic fact
    by quoting it next to an unrelated grounded number.
    """
    if value not in echoed:
        return False
    folded = reply.translate(_ARABIC_INDIC)
    window = folded[max(0, start - 20) : end + 20]
    words = {
        w.strip(".,!؟?;:()[]{}<>\"'«»*-–—/\\|")
        for w in window.split()
    }
    if not (words & _CORRECTION_MARKERS):
        return False
    for match in _NUMERAL_RE.finditer(folded):
        try:
            other = Decimal(match.group(0))
        except InvalidOperation:
            continue
        if other == value:
            continue
        if any(_numeral_matches_fact(match.group(0), fact) for fact in facts):
            return True
    return False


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
        # _PRICE_WORDS): only a tool fact may state a price. EXCEPTION:
        # a correction quotes the patient's wrong number to refute it
        # ("مش 50، سعره 200") — the quoted number is allowed when the
        # reply also states the tool-grounded correct number.
        if value in echoed and not _is_price_context(reply, match.start(), match.end()):
            continue
        if value in echoed and _is_price_context(reply, match.start(), match.end()):
            if _is_correction_echo(
                reply=reply,
                start=match.start(),
                end=match.end(),
                value=value,
                facts=facts,
                echoed=echoed,
            ):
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

    # The model bolds names in replies ("**تنظيف الأسنان**") — markdown
    # and punctuation clinging to a word must not stop it matching the
    # looked-up service name (live re-eval 2026-12-06: the book-slot
    # reply proposed correctly but was withheld because "**تنظيف" did
    # not match "تنظيف"). Strip those characters before stemming, in
    # both the service-name words and the reply-span words below.
    _TOKEN_NOISE_RE = re.compile(r"[*_`#،,.!؟?;:()\[\]{}<>\"'«»\-–—/\\|]")

    def _words(text):
        out = set()
        for raw in _fold(text or "").split():
            raw = _TOKEN_NOISE_RE.sub("", raw)
            stem = _strip_clitic(raw)
            if stem.startswith("ال") and len(stem) > 3:
                stem = stem[2:]
            if len(stem) >= 3:
                out.add(stem)
        return out

    # Price binding: for a price numeral, the service the reply
    # attributes it to is the service NAMED NEAREST to the numeral
    # (latest service word before it) — and the numeral must match
    # THAT service's facts. The old rule demanded EVERY word in a
    # 3-word window be a service word, so natural phrasing
    # ("سعر الفينير عندنا 1500 ريال", "التنظيف بياخد 30 دقيقة
    # وسعره 200") was withheld even
    # though the price came straight from the looked-up service (live
    # smoke eval 2026-12-06: 1500/200 withheld, lookup_service had
    # returned the exact price). Filler words are ignored; what
    # matters is WHICH service the price is attributed to. A price
    # attributed to the wrong service ("الفينير بـ 500" when 500 is
    # cleaning's price) is still blocked, because the numeral must
    # match the NAMED service's facts — and a price attributed to a
    # service that was never looked up at all is still blocked too,
    # because the numeral must match a fact of a service the reply
    # actually names among the looked-up ones. Only a bare/generic
    # price ("سعره 200 ريال") falls back to the flat check, as before.
    _GENERIC_PRICE_WORDS = {
        "سعر", "سعره", "سعرها", "تكلفه", "تكلفة", "cost", "price",
        "خدمه", "خدمة", "service", "جلسه", "جلسة", "session",
    }
    for match in _NUMERAL_RE.finditer(reply.translate(_ARABIC_INDIC)):
        numeral = match.group(0)
        if not _is_price_context(reply, match.start(), match.end()):
            continue
        # Correction carve-out (see check_grounding): a patient-echoed
        # price quoted to refute it ("مش 50، سعره 200") is not a price
        # the reply attributes to any service, so it is not bound.
        try:
            _value = Decimal(numeral)
        except InvalidOperation:
            continue
        if _is_correction_echo(
            reply=reply,
            start=match.start(),
            end=match.end(),
            value=_value,
            facts=all_facts,
            echoed=_patient_numerals(patient_messages),
        ):
            continue
        before = reply[: match.start()]
        # The span is the whole text before the numeral (not
        # sentence-bounded): a price in a later sentence still refers
        # to the service under discussion, and latest-position wins,
        # so a service named in the price's own sentence always beats
        # an earlier one.
        span = before
        # Ordered content stems of the span, same normalisation as
        # _words(); pure numerals are not service words.
        _span_words: list[str] = []
        for _raw in _fold(span).split():
            _raw = _TOKEN_NOISE_RE.sub("", _raw)
            _stem = _strip_clitic(_raw)
            if _stem.startswith("ال") and len(_stem) > 3:
                _stem = _stem[2:]
            if len(_stem) >= 3 and not _stem.isdigit():
                _span_words.append(_stem)
        # Nearest named service: the group whose service words occur
        # latest in the span (ties share the position).
        _nearest: list[tuple[dict, str]] = []
        _best_pos = -1
        for g in groups:
            group_words = set()
            for name in g["service_names"]:
                group_words |= _words(name)
            if not group_words:
                continue
            _pos = max(
                (i for i, w in enumerate(_span_words) if w in group_words),
                default=-1,
            )
            if _pos < 0:
                continue
            _name = g["service_names"][0] if g["service_names"] else ""
            if _pos > _best_pos:
                _best_pos = _pos
                _nearest = [(g, _name)]
            elif _pos == _best_pos:
                _nearest.append((g, _name))
        if not _nearest:
            # No looked-up service is named before this price. If the
            # text still names SOMETHING specific (a service word we
            # never looked up — "الفينير بـ 200" when only cleaning
            # was looked up), the price is unattributed and must fail:
            # the flat check alone would pass it, because the numeral
            # happens to appear in another service's facts. Only a
            # bare/generic price ("سعره 200 ريال") falls back to the
            # flat check, as before.
            _content = [
                w for w in _span_words if w not in _GENERIC_PRICE_WORDS
            ]
            if _content:
                return (
                    f"price numeral {numeral} not bound to any looked-up "
                    f"service (reply names {_content})"
                )
            continue
        ok = any(
            _numeral_matches_fact(numeral, fact)
            for g, _name in _nearest
            for fact in g["facts"]
        )
        if not ok:
            return (
                f"price numeral {numeral} not bound to service "
                f"{_nearest[0][1]!r}"
            )
    # --- weekday consistency ---
    # A weekday named in the reply must agree with a date the tools
    # returned. The check is per NAMED weekday, not per tool date: a
    # result may legitimately carry several dates (slots for the next 3
    # days), and a reply naming one of them is not wrong for not naming
    # the others. The old "every tool date must be named" rule withheld
    # correct replies whenever a result carried another date — e.g. a
    # metadata updated_at on a different weekday (live bug 2026-12-06,
    # trace d083f1f9), or a multi-day slot list. The protection is kept:
    # naming a weekday no tool date has (e.g. Tuesday for a Monday
    # appointment) still fails. With no tool dates at all the check is
    # skipped, as before.
    weekdays = _weekday_words_in(reply)
    if weekdays:
        dates = [d for g in groups for d in g["dates"]]
        date_weekdays: set[int] = set()
        for d in dates:
            try:
                date_weekdays.add(_date.fromisoformat(d).weekday())
            except ValueError:
                continue
        if date_weekdays:
            for wd in sorted(weekdays):
                if wd not in date_weekdays:
                    return (
                        f"weekday mismatch: reply names weekday(s) {sorted(weekdays)} "
                        f"but no tool date is weekday {wd}"
                    )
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
