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
