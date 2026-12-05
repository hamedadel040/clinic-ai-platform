"""Deterministic pre-fetch — run the lookups the model would run anyway,
before its first call, so the first model call already has the facts.

Latency problem (live, 2026-12-05): a price question costs 2 model
calls (search, then answer) and a booking proposal 3-4 (search, slots,
propose, answer), at ~3-8s a call through the gateway — and every
extra call is another chance to hit the gateway's per-minute 429
(Retry-After up to 20s). The model also re-searches a service it
already found (3 identical-ish searches in one turn, live run 4).

This module does the deterministic part server-side, with the REAL
tools, before the runner's first model call:

* resolve the service — from the booking already being collected
  (``pending_booking.service_id``), else by matching a distinctive
  word of an active service name in the patient's message;
* run ``lookup_service`` for it (price/duration facts);
* when the turn is a booking (booking words, or a pending booking
  being continued), resolve an unambiguous day and run
  ``get_free_slots`` for it.

The outcomes are injected into the transcript as genuine tool calls
with genuine results (the runner seeds its tool cache with them, so a
model re-call with the same arguments costs nothing) and recorded in
``tool_calls_made`` — so the grounding ledger and the verifier see
exactly the same facts as if the model had called the tools itself.
The reply itself is still composed live by the model; this module
never writes patient-facing text.

Conservative by design: anything ambiguous (two services match, a
weekday name that could mean today or next week, a failed tool call)
means NO prefetch for that piece — the turn falls back to the normal
tool loop, which is the pre-existing behaviour.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.models import ClinicService
from app.modules.ai.agents.clinic.tools._shared import (
    _fold_arabic,
    _strip_clitic,
    _word_arms,
)
from app.modules.ai.agents.clinic.tools._shared import ToolContext

#: Words that mean "book" (folded). A booking turn prefetches slots;
#: a plain price/details question prefetches the service search only.
_BOOKING_WORDS = ("احجز", "حجز", "موعد", "معاد", "ميعاد", "احجزي", "نحجز")

#: Weekday names resolve in CODE now (P1-4): the resolver returns
#: the NEXT occurrence of the weekday — never today, because "السبت"
#: on a Saturday could mean today or next week, and a wrong-day slot
#: injection would mislead the model into proposing the wrong day.
#: When the named weekday IS today, prefetch skips slots entirely
#: and the turn asks the patient instead.
_RELATIVE_DAY_WORDS: tuple[tuple[str, int], ...] = (
    ("بعد بكرة", 2),
    ("بعد بكره", 2),
    ("بكرة", 1),
    ("بكره", 1),
    ("غدا", 1),
    ("غداً", 1),
    ("tomorrow", 1),
    ("النهارده", 0),
    ("انهارده", 0),
    ("اليوم", 0),
    ("today", 0),
)

_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


#: Punctuation stripped before word matching: a trailing "؟" would
#: otherwise glue itself to the word ("الفينير؟" never equals
#: "فينير"). Letters kept are Arabic letters, Latin letters, digits.
_PUNCTUATION_RE = re.compile(r"[^0-9a-zA-Z\u0621-\u064A]+")


def _words(text: str) -> list[str]:
    """Words of a text, punctuation stripped, in order."""
    return _PUNCTUATION_RE.sub(" ", text or "").split()


def _message_words(text: str) -> set[str]:
    """Folded content words of a message, with match arms expanded."""
    words: set[str] = set()
    for raw in _words(_fold_arabic(text or "")):
        stem = _strip_clitic(raw)
        if not stem:
            continue
        words.update(_word_arms(stem))
    return words


def _service_words(name: str) -> set[str]:
    """Folded content words of a service name, with arms expanded."""
    words: set[str] = set()
    for raw in _words(_fold_arabic(name or "")):
        stem = _strip_clitic(raw)
        if stem:
            words.update(_word_arms(stem))
    return words


def distinctive_words(name: str, other_names: list[str]) -> set[str]:
    """Words that identify THIS service among the clinic's services.

    A word is distinctive when it appears in this name but not in
    every other service's name ("الأسنان" is in both dev-clinic
    services, so it identifies neither; "فينير" / "تنظيف" do).
    A clinic with one service: every word of its name is distinctive.
    """
    mine = _service_words(name)
    others = [_service_words(other) for other in other_names]
    if not others:
        return mine
    shared_by_all = set.intersection(*others) if others else set()
    return {word for word in mine if word not in shared_by_all}


def match_service(text: str, services: list) -> object | None:
    """The one service whose distinctive word the message contains.

    ``services`` are ClinicService rows (id, name). Returns the row, or
    None when nothing matches or two services match (ambiguous — the
    model disambiguates in the normal loop).
    """
    if not (text or "").strip() or not services:
        return None
    names = [service.name or "" for service in services]
    message_words = _message_words(text)
    matches = []
    for service in services:
        others = [name for name in names if name != (service.name or "")]
        if distinctive_words(service.name or "", others) & message_words:
            matches.append(service)
    if len(matches) == 1:
        return matches[0]
    return None


def has_booking_intent(text: str) -> bool:
    """True when the message asks to book (folded substring match)."""
    folded = _fold_arabic(text or "")
    return any(word in folded for word in _BOOKING_WORDS)


def parse_day(text: str, *, now: datetime | None = None) -> str | None:
    """An unambiguous day in the message, as an ISO date — or None.

    Only relative words with one meaning (بكرة / النهارده / بعد بكرة)
    and explicit ISO dates count. Weekday names are ambiguous (today
    vs next week) and return None on purpose.
    """
    folded = _fold_arabic(text or "")
    for word, offset in _RELATIVE_DAY_WORDS:
        if word in folded:
            base = now or datetime.now(UTC)
            return (base + timedelta(days=offset)).date().isoformat()
    match = _ISO_DATE_RE.search(text or "")
    if match:
        try:
            return date.fromisoformat(match.group(1)).isoformat()
        except ValueError:
            return None
    # P1-4 code-side weekday resolver: a weekday word resolves to its
    # NEXT occurrence as a tool fact; today is ambiguous -> None.
    from app.modules.ai.agents.clinic.booking_validation import (
        resolve_weekday_date,
    )

    resolved = resolve_weekday_date(text, now or datetime.now(UTC))
    if resolved is not None:
        resolved_date, is_today = resolved
        if is_today:
            return None
        return resolved_date.isoformat()
    return None


async def _load_services(
    session: AsyncSession, tenant_id: uuid.UUID, clinic_id: uuid.UUID
) -> list:
    """Active services of this clinic (id + name only)."""
    rows = (
        await session.execute(
            select(ClinicService).where(
                ClinicService.tenant_id == tenant_id,
                ClinicService.clinic_id == clinic_id,
                ClinicService.is_active.is_(True),
            )
        )
    ).scalars().all()
    return list(rows)


async def run_prefetch(
    ctx: ToolContext,
    *,
    user_message: str,
    pending_booking: dict | None = None,
    clinic_timezone: str | None = None,
) -> list[dict]:
    """Prefetch the lookups this turn would need. See the module docstring.

    Returns a list of ``{"name", "arguments", "outcome", "seconds"}``
    (at most two: a service search, then free slots). Empty when nothing
    can be resolved unambiguously, or when a tool call fails — the caller then
    runs the normal tool loop. Never raises for a bad message or a
    failed lookup: a prefetch failure must not fail the turn.
    """
    try:
        return await _run_prefetch(
            ctx,
            user_message=user_message,
            pending_booking=pending_booking,
            clinic_timezone=clinic_timezone,
        )
    except Exception:  # noqa: BLE001 — prefetch is best-effort, never fatal
        return []


async def _run_prefetch(
    ctx: ToolContext,
    *,
    user_message: str,
    pending_booking: dict | None,
    clinic_timezone: str | None,
) -> list[dict]:
    from app.modules.ai.agents.clinic.tools import specs as tool_specs

    if not (user_message or "").strip():
        return []
    services = await _load_services(ctx.session, ctx.tenant_id, ctx.clinic.id)
    if not services:
        return []

    service = None
    if pending_booking:
        service_id = pending_booking.get("service_id")
        if service_id:
            try:
                wanted = uuid.UUID(str(service_id))
            except (TypeError, ValueError):
                wanted = None
            if wanted is not None:
                service = next((s for s in services if s.id == wanted), None)
    if service is None:
        service = match_service(user_message, services)
    if service is None:
        return []

    prefetched: list[dict] = []
    search_args = {"query": _search_query(user_message, service, services)}
    _started = time.monotonic()
    outcome = await tool_specs.dispatch(ctx, "lookup_service", search_args)
    search_s = round(time.monotonic() - _started, 3)
    if outcome.get("status") != "ok":
        return []
    result = outcome.get("result") or {}
    if not result.get("services"):
        return []
    prefetched.append(
        {
            "name": "lookup_service",
            "arguments": search_args,
            "outcome": outcome,
            "seconds": search_s,
        }
    )

    # Slots only for a booking turn (or a booking being continued):
    # a price question must not pull slots the patient never asked for.
    if not (has_booking_intent(user_message) or pending_booking):
        return prefetched
    day = None
    if pending_booking and pending_booking.get("date"):
        try:
            day = date.fromisoformat(str(pending_booking["date"])[:10]).isoformat()
        except ValueError:
            day = None
    if day is None:
        try:
            tz = ZoneInfo(clinic_timezone or "Asia/Riyadh")
        except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
            tz = ZoneInfo("UTC")
        day = parse_day(user_message, now=datetime.now(tz))
    if day is None:
        return prefetched
    slots_args = {"service_id": str(service.id), "date": day, "days": 1, "booking_intent": True}
    _started = time.monotonic()
    slots_outcome = await tool_specs.dispatch(ctx, "get_free_slots", slots_args)
    slots_s = round(time.monotonic() - _started, 3)
    if slots_outcome.get("status") == "ok":
        prefetched.append(
            {
                "name": "get_free_slots",
                "arguments": slots_args,
                "outcome": slots_outcome,
                "seconds": slots_s,
            }
        )
    return prefetched


def _search_query(user_message: str, service, services: list) -> str:
    """The search query the prefetch runs: the matched word when the
    message named the service (so the result is what the model would
    have found itself — one service, not every service sharing a word
    like "الأسنان"), else the service name (pending-booking case)."""
    message_words = _message_words(user_message)
    names = [s.name or "" for s in services]
    others = [name for name in names if name != (service.name or "")]
    for word in sorted(distinctive_words(service.name or "", others)):
        if word in message_words:
            return word
    return service.name or ""
