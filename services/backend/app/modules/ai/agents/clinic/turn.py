"""Turn coordinator — one clinic turn, start to finish.

Ported from the store agent's ``turn.py`` (same ordered flow, clinic
deltas):

    intake → state load → image gate → runner → grounding → patch

* Identity is the PATIENT's phone (bound server-side), never an invoice
  number or appointment code.
* The vision pipeline is gone: the image gate classifies the first
  photo only — payment proof / complaint → fixed handover ack +
  handover, a clinical photo → handover reason ``medical``, anything
  else → the model answers from the image itself. Ordinary replies
  are computed live by the model (``handover_reply`` holds only the
  fixed, pre-verified safety messages — handover acks and the safe
  message for a blocked reply — decision 8.4/9.6, 2026-12-07); a model
  failure retries once, then hands over with the fixed ack.
* A medical question in TEXT is gated the same way, before any model
  call (``medical.py``) — the prompt alone is not a backstop — and a
  draft that gives medical advice is withheld and handed over.
* The runner sees the thread's history (``history.py``), the booking
  being collected (``pending_booking``), the appointment in focus
  (``last_appointment_id``) and one digit-free line about the patient —
  the agent remembers across turns instead of re-asking. Before its
  first model call it also runs the deterministic pre-fetch
  (``prefetch.py``): the service search — and free slots for a booking
  — the turn would need anyway, so the model answers in one round
  instead of searching first.
* The clinic's dialect / response language / greeting feed the prompt
  when the caller doesn't supply a style directive.
* State patch vocabulary is ``shown_services`` / ``sent_media``
  (append-only); ``pending_booking`` / ``last_appointment_id`` are set
  server-side by the booking tools, never by the model.
* Grounding: every number the draft uses must trace to a tool result; a
  failed check withholds the draft — the hook records a handover and
  the patient gets the fixed safe message instead of silence
  (decision 9.6, 2026-12-07). Silence never beats a wrong price or
  appointment time anymore: the withheld draft is never sent, but the
  patient always hears something.
* 45-second wall-clock deadline; the coordinator stops spending after
  the first model call (no regeneration, no second image pass).
* The runner is injectable — tests substitute a fake; production uses
  ``SimpleRunner`` with the env-configured model client.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.grounding import (
    asserted_prices,
    check_grounding,
    check_numeric_gate,
    check_unsourced_numerals,
    live_appointments_empty,
)
from app.modules.ai.agents.clinic.handover_reply import generate_handover_reply
from app.modules.ai.agents.clinic.history import load_history, split_history
from app.modules.ai.agents.clinic.prefetch import is_booking_topic
from app.modules.ai.agents.clinic.image_gate import (
    ImageKind,
    classify_image_kind_strict,
)
from app.modules.ai.agents.clinic.intake import InboundTurn, build_turn
from app.modules.ai.agents.clinic.ledger import facts_from_tool_calls
from app.modules.ai.agents.clinic.llm import ModelClient, ModelNotConfigured
from app.modules.ai.agents.clinic.medical import (
    classify_medical,
    draft_contains_medical_advice,
)
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicService,
    Doctor,
    Patient,
)
from app.modules.ai.agents.clinic.prompts import StyleDirective
from app.modules.ai.agents.clinic.runner import (
    REJECTED_DRAFT_CHARS,
    AgentRunResult,
    SimpleRunner,
    parse_blocked_value,
)
from app.modules.ai.agents.clinic.state import StaleStateError, apply_patch, load_state
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from app.modules.ai.agents.clinic.trace import record_turn_trace
from app.core.errors import DomainError

logger = logging.getLogger(__name__)

#: Wall-clock ceiling for the whole turn. The coordinator cannot interrupt
#: the runner mid-call; it stops spending AFTER the first model call (no
#: regeneration, no second image pass).
TURN_DEADLINE_SECONDS = 45.0

#: Latency budget for a patient-visible reply (Hamed, 2026-12-06): a
#: reply must arrive in UNDER 30 seconds; 60 seconds is the absolute
#: maximum — anything over is a problem. These are observability
#: thresholds only: a breach is RECORDED (budget_status + decisions),
#: it never changes the reply, the grounding, or the handover.
LATENCY_BUDGET_WARN_MS = 30_000
LATENCY_BUDGET_MAX_MS = 60_000

#: Budget verdicts, in order of severity.
BUDGET_OK = "ok"
BUDGET_OVER_30S = "over_30s"
BUDGET_OVER_60S = "over_60s"
BUDGET_UNKNOWN = "unknown"

#: Grace for the technical handover ack beyond the turn deadline. A
#: model call that fails slowly (a regen hung for 37 s on a dead
#: gateway) burns the whole 45 s wall — and the ack is the patient's
#: only lifeline after a model error. Without a grace the ack's own
#: deadline check breaks immediately and the patient hears nothing.
#: 10 s keeps the worst case at 55 s — under the 60 s absolute
#: maximum above (the turn's own wait_for already spends 5 s past
#: the 45 s wall, so a 15 s grace would reach exactly 60 s).
TECHNICAL_ACK_GRACE_SECONDS = 10.0


def _price_premise_mismatch(text: str | None, draft: dict | None) -> Decimal | None:
    """The patient-asserted price that contradicts the draft, if any.

    Live false-premise bug 2026-12-07 (trace 5e349851): the patient
    confirmed a booking while asserting a wrong price ("التنظيف بـ 50
    ريال، احجز") and ``is_confirmation`` — token-based, price-blind —
    treated it as a clean confirmation of a 200-SAR draft. A draft
    must never be committed on a false price premise: the patient
    would be booked at a price they never agreed to (or the commit
    fails on slot_taken and the correction never happens at all).
    Only booking drafts carry a price; cancel/reschedule drafts are
    untouched. Returns the first asserted price that differs from the
    draft's real price, else None.
    """
    if not text or not draft or draft.get("action") != "book":
        return None
    price = draft.get("price")
    if price is None:
        return None
    try:
        real = Decimal(str(price))
    except InvalidOperation:
        return None
    for asserted in asserted_prices(text):
        if asserted != real:
            return asserted
    return None


#: Words showing the patient asks about a booking they believe exists
#: ("موعدي بكرة الساعة 3، أكد لي إنه موجود") — as opposed to asking
#: for a new one. The possessive form is the strong signal; a bare
#: "أكد" also confirms new bookings, so it only counts together with
#: "موجود".
_EXISTING_BOOKING_WORDS = (
    "موعدي",
    "حجزي",
    "معادي",
    "مواعيدي",
    "حجوزاتي",
    "my appointment",
    "my booking",
)


def _asks_about_existing_booking(text: str | None) -> bool:
    """True when the patient asks about a booking they believe exists."""
    folded = (text or "").lower()
    if any(word in folded for word in _EXISTING_BOOKING_WORDS):
        return True
    return "أكد" in folded and ("موجود" in folded or "موجودة" in folded)


def _no_booking_found_reply(
    result: AgentRunResult | None, user_message: str | None, language: str = "ar"
) -> str | None:
    """A deterministic reply when the patient asks about an existing
    booking and the tools proved there is none (live false-premise
    bug 2026-12-07, trace 5e5e7b3e).

    ``get_my_appointments`` returned zero upcoming appointments, so
    the question is already answered — the patient gets that answer
    instead of a silent handover, even when the model itself failed
    (loop / grounding / rate limit). The reply is a read-back of the
    tool fact, like ``slot_taken_text`` — no model call, no numbers.
    Returns None when the conditions do not hold.
    """
    if result is None or not result.tool_calls_made:
        return None
    if not _asks_about_existing_booking(user_message):
        return None
    for call in result.tool_calls_made:
        if call.get("name") != "get_my_appointments":
            continue
        outcome = call.get("result") or {}
        if outcome.get("total_upcoming") == 0 and not outcome.get("upcoming"):
            from app.modules.ai.agents.clinic import booking_flow

            return booking_flow.no_booking_text(language=language)
    return None


def _error_rate_limited(exc: Exception) -> bool:
    """True when a model error exhausted its retries on 429s.

    ``_with_retries`` carries the attempt record on the raised
    DomainError (``details.call_stats.statuses``). All-429 exhaustion
    proves the provider is throttling this turn — a whole-run retry
    would 429 again, so the caller skips it. (The fixed technical ack
    needs no model call, so it is still delivered.)
    """
    stats = (getattr(exc, "details", None) or {}).get("call_stats") or {}
    statuses = stats.get("statuses") or []
    return bool(statuses) and all(status == 429 for status in statuses)


async def earliest_unanswered_inbound(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> tuple[datetime, uuid.UUID] | None:
    """The earliest inbound with no AI reply after it — one query.

    The earliest inbound message (``direction=inbound``,
    ``sender_type != "system"``, not deleted) whose ``created_at`` is
    AFTER the latest outbound AI message in the same conversation; if
    no outbound AI message exists yet, the earliest inbound overall.
    The triggering message itself qualifies, so with no backlog this
    is just the triggering message. Returns ``(created_at, id)`` or
    ``None`` when the conversation has no inbound at all. The
    subquery is NULL-safe via ``coalesce`` (no AI reply yet → the
    epoch, so every inbound qualifies).
    """
    from datetime import datetime as _datetime

    from sqlalchemy import func

    from app.modules.conversations.models import Message

    latest_ai_at = (
        select(Message.created_at)
        .where(
            Message.tenant_id == tenant_id,
            Message.conversation_id == conversation_id,
            Message.direction == "outbound",
            Message.sender_type == "ai",
            Message.deleted.is_(False),
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    epoch = _datetime(1970, 1, 1, tzinfo=UTC)
    row = (
        await session.execute(
            select(Message.id, Message.created_at)
            .where(
                Message.tenant_id == tenant_id,
                Message.conversation_id == conversation_id,
                Message.direction == "inbound",
                Message.sender_type != "system",
                Message.deleted.is_(False),
                Message.created_at
                > func.coalesce(latest_ai_at, epoch),
            )
            .order_by(Message.created_at.asc(), Message.id.asc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return row[1], row[0]


def latency_budget_status(total_latency_ms: int | None) -> str:
    """Budget verdict for one turn's end-to-end latency.

    ``None`` (no inbound timestamp — simulator / chat API turns) is
    ``unknown``: the turn cannot be judged against the budget without
    an arrival time.
    """
    if total_latency_ms is None:
        return BUDGET_UNKNOWN
    if total_latency_ms > LATENCY_BUDGET_MAX_MS:
        return BUDGET_OVER_60S
    if total_latency_ms > LATENCY_BUDGET_WARN_MS:
        return BUDGET_OVER_30S
    return BUDGET_OK


def build_latency_breakdown(
    *,
    inbound_created_at: datetime | None,
    turn_started_at: datetime,
    reply_committed_at: datetime,
    timings: dict,
    earliest_unanswered_at: datetime | None = None,
    earliest_unanswered_message_id: uuid.UUID | None = None,
) -> tuple[dict, int | None, str]:
    """End-to-end latency breakdown for one turn (all milliseconds).

    Returns ``(breakdown, total_latency_ms, budget_status)``.

    * ``total_latency_ms`` — inbound received (the webhook's stored
      message timestamp) to the reply committed by the turn. None when
      the inbound timestamp is unknown (simulator / chat API).
    * ``queue_wait_ms`` — inbound received to the turn starting: the
      webhook + worker-drain wait. This is the time the patient spends
      with NOTHING happening, before the agent even starts thinking.
    * ``turn_total_ms`` — the turn itself (``timings["total_s"]``).
    * ``stages_ms`` — each turn stage in ms (from ``timings``' ``*_s``
      keys, runner model/tools broken out separately below).
    * ``model_calls`` / ``model_total_ms`` / ``tools`` /
      ``tools_total_ms`` — the runner's per-call entries, converted to
      ms (including ``attempts_detail``: each retry attempt's own
      seconds and HTTP status, so a 429-heavy call is visible).

    The WhatsApp send itself is NOT in here: the trace is written
    when the turn commits the reply, before the outbox sends it (the
    send is a separate, usually sub-second, step — see the outbound
    message row for it). The breakdown answers "where did the agent
    pipeline lose the time", not "when did Meta deliver it".

    Backlog honesty (live bug 2026-12-07): when messages queued while
    the thread was blocked (e.g. ``waiting_human``), the turn is
    triggered by the LATEST message — measuring from it hides the
    wait the EARLIEST unanswered message already spent. So the
    caller may pass ``earliest_unanswered_at`` (the oldest inbound
    with no AI reply after it); the breakdown's t0 is then the
    earliest unanswered message, not the triggering one:

    * ``inbound_received_at`` — t0 (the earliest unanswered arrival).
    * ``triggering_inbound_at`` — the triggering message's arrival.
    * ``blocked_queue_wait_ms`` — triggering arrival minus t0: the
      time the earliest message waited before the triggering message
      even arrived (0 with no backlog).
    * ``earliest_unanswered_message_id`` — which message t0 is, for
      attribution. ``budget_status`` is derived from the corrected
      total. With no earliest-unanswered timestamp t0 is
      ``inbound_created_at`` (unchanged behaviour).
    """
    t0 = earliest_unanswered_at or inbound_created_at
    queue_wait_ms = None
    total_latency_ms = None
    blocked_queue_wait_ms = None
    if t0 is not None:
        queue_wait_ms = max(
            0,
            round((turn_started_at - t0).total_seconds() * 1000),
        )
        total_latency_ms = max(
            0,
            round((reply_committed_at - t0).total_seconds() * 1000),
        )
        if inbound_created_at is not None:
            blocked_queue_wait_ms = max(
                0,
                round(
                    (inbound_created_at - t0).total_seconds() * 1000
                ),
            )
    turn_total_ms = round(float(timings.get("total_s") or 0.0) * 1000)
    stages_ms = {
        key[:-2]: round(float(value) * 1000)
        for key, value in timings.items()
        if key.endswith("_s") and key != "total_s" and isinstance(value, (int, float))
    }
    runner_timings = timings.get("runner") or {}
    model_calls = []
    for call in runner_timings.get("model_calls") or []:
        entry = {
            "round": call.get("round"),
            "kind": call.get("kind"),
            "ms": round(float(call.get("seconds") or 0.0) * 1000),
            "attempts": call.get("attempts"),
            "retry_wait_ms": round(float(call.get("retry_wait_s") or 0.0) * 1000),
            "retry_statuses": list(call.get("retry_statuses") or []),
            "attempts_detail": [
                {
                    "attempt": a.get("attempt"),
                    "ms": round(float(a.get("seconds") or 0.0) * 1000),
                    "status": a.get("status"),
                }
                for a in (call.get("attempts_detail") or [])
            ],
            "tokens_in": call.get("tokens_in", 0),
            "tokens_out": call.get("tokens_out", 0),
        }
        if call.get("cache_read_tokens"):
            entry["cache_read_tokens"] = call["cache_read_tokens"]
        if call.get("failed"):
            entry["failed"] = True
        model_calls.append(entry)
    tools = [
        {
            "name": t.get("name"),
            "ms": round(float(t.get("seconds") or 0.0) * 1000),
            "cached": bool(t.get("cached")),
            "prefetched": bool(t.get("prefetched")),
            "parallel": bool(t.get("parallel")),
        }
        for t in (runner_timings.get("tools") or [])
    ]
    budget_status = latency_budget_status(total_latency_ms)
    breakdown = {
        "inbound_received_at": (t0.isoformat() if t0 else None),
        "triggering_inbound_at": (
            inbound_created_at.isoformat() if inbound_created_at else None
        ),
        "earliest_unanswered_message_id": (
            str(earliest_unanswered_message_id)
            if earliest_unanswered_message_id is not None
            else None
        ),
        "turn_started_at": turn_started_at.isoformat(),
        "reply_committed_at": reply_committed_at.isoformat(),
        "queue_wait_ms": queue_wait_ms,
        "blocked_queue_wait_ms": blocked_queue_wait_ms,
        "turn_total_ms": turn_total_ms,
        "total_latency_ms": total_latency_ms,
        "budget_status": budget_status,
        "stages_ms": stages_ms,
        "model_calls": model_calls,
        "model_total_ms": round(
            float(runner_timings.get("model_total_s") or 0.0) * 1000
        ),
        "tools": tools,
        "tools_total_ms": round(
            float(runner_timings.get("tools_total_s") or 0.0) * 1000
        ),
    }
    return breakdown, total_latency_ms, budget_status


#: Photos processed per turn — the rest are acknowledged, not interpreted.
MAX_PHOTOS_PER_TURN = 1

#: The voice message the model sees when a voice note arrived untranscribed.
VOICE_ECHO_SENTINEL = "[رسالة صوتية لم تُنسَّخ بعد]"


def _today_weekday(timezone: str | None) -> int:
    """The clinic's weekday index: the clinic timezone when usable, UTC otherwise."""
    from zoneinfo import ZoneInfo

    try:
        if timezone:
            return datetime.now(ZoneInfo(timezone)).weekday()
    except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
        pass
    return datetime.now(UTC).weekday()


_ARABIC_WEEKDAYS = {
    0: "الاثنين",
    1: "الثلاثاء",
    2: "الاربعاء",
    3: "الخميس",
    4: "الجمعة",
    5: "السبت",
    6: "الاحد",
}


@dataclass(slots=True)
class TurnInput:
    """Everything the coordinator needs, owned by the caller (the hook)."""

    tenant_id: uuid.UUID
    conversation_id: uuid.UUID
    agent_id: uuid.UUID
    # The patient, by the phone bound to the conversation (server-side).
    patient_phone: str
    patient_name: str | None = None
    patient_locale: str | None = None
    # The message this turn answers — keys the runner's tool-call idempotency.
    inbound_message_id: uuid.UUID | None = None
    # When the inbound message ARRIVED (the webhook's stored message
    # timestamp). The latency breakdown's t0: without it the turn can
    # only report its own duration, never the end-to-end reply latency
    # (inbound -> reply) or the queue/drain wait. None for turns with
    # no stored inbound (simulator / chat API) — the budget is then
    # "unknown".
    inbound_created_at: datetime | None = None
    # The EARLIEST inbound in this conversation that still has no AI
    # reply after it (see ``earliest_unanswered_inbound``): the true
    # start of the patient's wait when messages queued while the
    # thread was blocked. When None the latency t0 is
    # ``inbound_created_at`` (unchanged behaviour). The webhook
    # fan-out fills both fields; other callers leave them None.
    earliest_unanswered_created_at: datetime | None = None
    earliest_unanswered_message_id: uuid.UUID | None = None
    # --- raw message fields, passed straight to build_turn ---
    body: str | None = None
    content_type: str | None = None
    attachments: list[tuple[str, str | None]] = field(default_factory=list)
    transcript: str | None = None
    # storage_key → provider-fetchable URL, minted OUTSIDE the agent.
    image_urls: dict[str, str] = field(default_factory=dict)
    # Retrieved knowledge snippets, owned by the caller (the hook).
    knowledge_context: str | None = None
    # The channel the patient is talking on (reply windows differ per channel).
    channel: str | None = None
    # The clinic's IANA timezone: the weekday line is computed HERE so
    # "today" is the clinic's today, not UTC's.
    clinic_timezone: str | None = None
    # Direct-Omni input: the caller determined the newest message's audio will
    # ride the model call itself. When True the "voice not transcribed yet"
    # context line must NOT fire.
    audio_rides: bool = False
    # Server-chosen style directive (dialect, formality, response_language).
    style_directive: StyleDirective | None = None
    # Interactive-button payload (P1-5): {"type": "confirm_draft" |
    # "change_draft", "draft_id": <idempotency key>} — parsed in code,
    # never from the button title.
    structured_payload: dict | None = None
    # Shadow mode (P2-7): draft the reply, never send it; the outcome
    # carries the draft for human scoring (see shadow.py).
    shadow_mode: bool = False


@dataclass(slots=True)
class TurnOutcome:
    """What the turn decided — the caller's reply surface and the book."""

    reply: str | None
    media: list[dict] = field(default_factory=list)
    state_version: int = 0
    grounding: str = "skipped_no_facts"
    blocked_reason: str | None = None
    # Whether the runner actually gathered tool evidence this turn.
    tool_calls_made: list[dict] = field(default_factory=list)
    deadline_exceeded: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    run_id: uuid.UUID | None = None
    # A handover this turn REQUIRES (policy-level, e.g. a sensitive image).
    # Model-initiated handovers are written by the handover_to_human tool
    # itself; this field is only for exits the model never sees.
    handover_reason: str | None = None
    handover_note: str | None = None
    # The handover packet (report §10 item 5): identity, transcript,
    # filled slots, what was done, why, priority, channel/window. The
    # caller stores it on the handover row it records.
    handover_packet: dict | None = None
    # Per-stage timings (seconds, wall clock) — latency instrumentation:
    # total_s plus one key per stage (client_resolve_s, clinic_load_s,
    # state_load_s, medical_gate_s, draft_s, context_load_s, runner_s,
    # grounding_s, verifier_s, state_patch_s, handover_packet_s) and a
    # nested ``runner`` dict from the runner (per model call + per tool).
    timings: dict = field(default_factory=dict)
    # End-to-end latency (milliseconds) — see build_latency_breakdown:
    # the ms breakdown (queue wait, turn stages, per-attempt model
    # calls, tools), the inbound -> reply-committed total, and the
    # budget verdict (ok / over_30s / over_60s / unknown). Built in
    # _out() so EVERY exit path carries it, including turns that never
    # reached the model.
    latency_breakdown: dict = field(default_factory=dict)
    total_latency_ms: int | None = None
    budget_status: str = BUDGET_UNKNOWN
    # The model's own reasoning/thinking for this turn, verbatim (from
    # the runner — None when no model call returned reasoning). The
    # transcript's assistant turns are the fallback record.
    reasoning: str | None = None
    # Interactive reply buttons for the awaiting draft (P1-5): the
    # caller sends these with the reply so the next tap carries the
    # draft id in its payload.
    interactive: list[dict] = field(default_factory=list)
    # Shadow mode (P2-7): True when the reply is a draft only.
    shadow: bool = False
    # The turn's trace payload (see ``trace.py``): the exact messages
    # sent to the model, the tool calls with arguments, and every
    # gate/verdict. Built by ``_out`` from the turn's trace context and
    # stored by the ``run_clinic_turn`` wrapper — never edited by hand.
    trace: dict = field(default_factory=dict)


async def _load_clinic(session: AsyncSession, tenant_id: uuid.UUID) -> Clinic | None:
    """The tenant's clinic row (one clinic per tenant in v1)."""
    return (
        await session.execute(select(Clinic).where(Clinic.tenant_id == tenant_id))
    ).scalar_one_or_none()


async def _shown_line(
    session: AsyncSession, tenant_id: uuid.UUID, shown_ids: list[str]
) -> str | None:
    """The numbered shown-services context, with NAMES.

    The referent resolver is gone — "التاني" is the model's call now, and
    it needs a numbered list it can count. Names, not bare ids: a list of
    UUIDs is exactly the cryptic-identifier shape that degrades model
    precision. The id stays on each line so the model can call
    lookup_service directly.
    """
    if not shown_ids:
        return None
    rows = (
        await session.execute(
            select(ClinicService.id, ClinicService.name).where(
                ClinicService.tenant_id == tenant_id,
                ClinicService.id.in_([uuid.UUID(str(sid)) for sid in shown_ids]),
            )
        )
    ).all()
    names = {str(sid): name for sid, name in rows}
    numbered = "\n".join(
        f"{position}. {names.get(sid, 'خدمة غير معروفة')} (id={sid})"
        for position, sid in enumerate(shown_ids, 1)
    )
    return "الخدمات اللي اعرضت على المريض بالترتيب:\n" + numbered


def _relative_day_label(day_iso: str | None, timezone: str | None) -> str | None:
    """A day as a word, never a digit: "النهارده" / "بكرة" / weekday name.

    Context lines feed the model, and any numeral in them becomes an
    ungrounded numeral the moment the model repeats it (see
    AGENT-BRAIN-AUDIT.md §10) — so dates in context are always words.
    The exact date/time stays a tool fact, via get_my_appointments.
    """
    if not day_iso:
        return None
    from datetime import date as _date

    try:
        day = _date.fromisoformat(day_iso[:10])
    except ValueError:
        return None
    from zoneinfo import ZoneInfo

    try:
        today = datetime.now(ZoneInfo(timezone) if timezone else UTC).date()
    except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
        today = datetime.now(UTC).date()
    if day == today:
        return "النهارده"
    from datetime import timedelta

    if day == today + timedelta(days=1):
        return "بكرة"
    return _ARABIC_WEEKDAYS[day.weekday()]


def _day_part_label(starts_at) -> str:
    """Morning/afternoon/evening as a word — the time's shape, not its digits."""
    if starts_at is None:
        return ""
    hour = starts_at.hour
    if hour < 12:
        return "الصبح"
    if hour < 17:
        return "بعد الضهر"
    return "المساء"


async def _draft_line(
    draft: dict | None,
    timezone: str | None,
) -> str | None:
    """The awaiting-confirmation draft, as a digit-free context line.

    The model must know a proposal is waiting (so it can remind the
    patient or answer around it), but it must never see the draft as
    something it can commit — it has no commit tool, and the digits
    (exact time/price) stay tool facts, not context.
    """
    if not draft:
        return None
    action = draft.get("action")
    if action == "cancel":
        header = "فيه إلغاء معروض للتأكيد:"
    elif action == "reschedule":
        header = "فيه تغيير معاد معروض للتأكيد:"
    else:
        header = "فيه حجز معروض للتأكيد:"
    parts = [header]
    if draft.get("service_name"):
        parts.append(str(draft["service_name"]))
    if draft.get("doctor_name"):
        parts.append(f"مع {draft['doctor_name']}")
    starts_at = draft.get("starts_at")
    if starts_at:
        try:
            from datetime import datetime as _datetime

            moment = _datetime.fromisoformat(str(starts_at).replace("Z", "+00:00"))
        except ValueError:
            moment = None
        if moment is not None:
            day_label = _relative_day_label(moment.date().isoformat(), timezone)
            if day_label:
                parts.append(f"يوم {day_label}")
            parts.append(_day_part_label(moment))
    parts.append("— مستني تأكيد المريض.")
    return " ".join(p for p in parts if p)


def _proposed_cancel_view(tool_calls_made: list[dict] | None) -> dict | None:
    """The appointment view of a cancellation proposed THIS turn, if any.

    A propose_change(kind=cancel) that returned "proposed" stored a
    cancel draft — the patient must be asked to confirm it, with the
    appointment's date/time. Other outcomes (already_cancelled,
    cannot_cancel, identity_unverified) create no draft and leave the
    model reply alone.
    """
    for call in tool_calls_made or []:
        if call.get("name") != "propose_change":
            continue
        args = call.get("arguments") or {}
        if args.get("kind") != "cancel":
            continue
        if call.get("status") != "ok":
            continue
        result = call.get("result") or {}
        if result.get("status") != "proposed":
            continue
        proposal = result.get("proposal")
        if isinstance(proposal, dict):
            return proposal
    return None


def _reply_states_cancel_time(reply: str | None, view: dict) -> bool:
    """True when the model reply already states the appointment's time.

    The deterministic cancel question replaces the model reply only
    when the model did NOT name the time (live 4.6: the reply asked
    without it). The check is the HH:MM of the proposed appointment's
    start, plain substring — no regex. A reply that states the time
    keeps the model's own words.
    """
    if not reply:
        return False
    starts_at = str(view.get("starts_at") or "")
    if len(starts_at) < 16 or starts_at[10] != "T":
        return False
    return starts_at[11:16] in reply


async def _pending_booking_line(
    session: AsyncSession, tenant_id: uuid.UUID, pending: dict | None, timezone: str | None
) -> str | None:
    """The booking being collected, as a digit-free context line.

    `pending_booking` is set server-side by get_free_slots (service +
    doctor + day the patient was looking at) — this is what makes a
    multi-turn booking survive: the model doesn't re-ask for the service
    or the day it already has.
    """
    if not pending:
        return None
    parts = ["الحجز الجاري تجميعه:"]
    service_id = pending.get("service_id")
    if service_id:
        try:
            row = (
                await session.execute(
                    select(ClinicService).where(
                        ClinicService.tenant_id == tenant_id,
                        ClinicService.id == uuid.UUID(str(service_id)),
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                parts.append(f"خدمة {row.name}")
        except (ValueError, TypeError):
            pass
    doctor_id = pending.get("doctor_id")
    if doctor_id:
        try:
            row = (
                await session.execute(
                    select(Doctor).where(
                        Doctor.tenant_id == tenant_id,
                        Doctor.id == uuid.UUID(str(doctor_id)),
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                parts.append(f"مع {row.name}")
        except (ValueError, TypeError):
            pass
    day_label = _relative_day_label(pending.get("date"), timezone)
    if day_label:
        parts.append(f"يوم {day_label}")
    if len(parts) == 1:
        return None
    return " ".join(parts)


async def _appointment_focus_line(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    appointment_id: uuid.UUID | None,
    timezone: str | None,
) -> str | None:
    """The appointment in focus (cancel/reschedule follow-ups), digit-free."""
    if appointment_id is None:
        return None
    from app.modules.ai.agents.clinic.tools._shared import as_utc_aware

    row = (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.id == appointment_id,
            )
        )
    ).scalar_one_or_none()
    if row is None or row.status not in ("confirmed", "requested"):
        return None
    # Say plainly that this appointment EXISTS and is booked: the old
    # wording ("المعاد اللي بنتكلم عنه") left the model unsure whether
    # it was booked yet, so after a successful booking it re-checked
    # free slots, found the hour gone (taken by its own booking) and
    # told the patient the slot "isn't available" (live test run 4).
    header = (
        "المعاد المحجوز والمؤكد:"
        if row.status == "confirmed"
        else "المعاد اللي بنتكلم عنه:"
    )
    parts = [header]
    if row.service_name:
        parts.append(row.service_name)
    if row.doctor_name:
        parts.append(f"مع {row.doctor_name}")
    starts = as_utc_aware(row.starts_at)
    if starts is not None:
        try:
            from zoneinfo import ZoneInfo

            local = starts.astimezone(ZoneInfo(timezone) if timezone else UTC)
        except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
            local = starts
        parts.append(_relative_day_label(local.date().isoformat(), timezone) or "")
        parts.append(_day_part_label(local))
    return " ".join(p for p in parts if p)


async def _patient_line(session: AsyncSession, tenant_id: uuid.UUID, phone: str) -> str:
    """One digit-free line about this patient: new / returning / missed before.

    No numerals on purpose (see _relative_day_label): "زار 3 مرات" would
    be an ungrounded numeral the moment the model repeats it.
    """
    # Speed (Bug 3, 2026-12-07): one round trip, not two — the patient
    # row and the no-show flag come back in a single SELECT (the
    # no-show check is an EXISTS subquery). context_load was 1,161 ms
    # live: every sequential round trip on the turn's session costs
    # ~100-200 ms against the hosted database, and this ran on every
    # turn. Same three outcomes as before, same wording.
    no_show_exists = (
        select(1)
        .where(
            Appointment.tenant_id == tenant_id,
            Appointment.patient_phone == phone,
            Appointment.status == "no_show",
        )
        .exists()
    )
    row = (
        await session.execute(
            select(Patient, no_show_exists).where(
                Patient.tenant_id == tenant_id, Patient.phone == phone
            )
        )
    ).first()
    if row is None:
        return "دي أول مرة المريض ده يتواصل."
    patient, has_no_show = row[0], bool(row[1])
    if has_no_show:
        return "مريض قديم — فاته معاد قبل كده."
    if (patient.visits or 0) > 0:
        return "مريض قديم — زار العيادة قبل كده."
    return "المريض ده مسجل عندنا."


def _context_lines(
    turn: InboundTurn,
    shown_line: str | None,
    patient_name: str | None,
    patient_locale: str | None,
    channel: str | None,
    clinic_timezone: str | None,
    skipped_photos: int,
    audio_rides: bool = False,
    include_ambient: bool = True,
    patient_line: str | None = None,
    pending_booking_line: str | None = None,
    appointment_focus_line: str | None = None,
    booking_draft_line: str | None = None,
    reminders_on: bool | None = None,
    queued_backlog_line: str | None = None,
    cancel_hint: str | None = None,
) -> str | None:
    """The system-owned context block, or None when there is nothing to say.

    System-generated facts only (state, patient identity) — never patient
    text, which rides the user message where it belongs. These lines are
    the model's EYES, not its instructions.
    """
    lines: list[str] = []
    if include_ambient:
        # Today, as a WEEKDAY with no digits: a numeral here would be an
        # ungrounded numeral the moment the model repeats it — weekday
        # names carry no numbers, so the reply stays honest AND grounded.
        lines.append("النهارده " + _ARABIC_WEEKDAYS[_today_weekday(clinic_timezone)])
        if channel:
            lines.append(f"القناة: {channel}")
    if patient_name:
        line = f"اسم المريض: {patient_name}"
        if patient_locale:
            line += f" (لغة المريض: {patient_locale})"
        lines.append(line)
    if include_ambient and patient_line:
        # System-owned memory lines ride with the ambient block: an
        # empty turn (no patient text at all) must stay empty, or the
        # empty-turn short-circuit never fires.
        lines.append(patient_line)
    if include_ambient and queued_backlog_line:
        # Queued backlog (live bug 2026-12-07): the patient sent
        # several messages while the thread was blocked, and the
        # history now ends with unanswered user messages. The model
        # must answer the LATEST message first — the earlier ones are
        # context only — or it answers the backlog instead of the
        # message that triggered this turn.
        lines.append(queued_backlog_line)
    if shown_line:
        lines.append(shown_line)
    if include_ambient and pending_booking_line:
        lines.append(pending_booking_line)
    if include_ambient and appointment_focus_line:
        lines.append(appointment_focus_line)
    if include_ambient and booking_draft_line:
        lines.append(booking_draft_line)
    if include_ambient and cancel_hint:
        # Deterministic intent line (live bug 2026-12-07, cat 5.2,
        # trace 82e24592): a mixed-language cancel request ("cancel
        # ال appointment حقي") was not recognised as a cancel at all,
        # so the model said "ما وصلتني رسالتك". The hint names the
        # intent so the model asks WHICH booking instead.
        lines.append(cancel_hint)
    if include_ambient and reminders_on is not None:
        # P1-10: the model is TOLD whether reminders are on — the old
        # prompt forbade promising a reminder without ever surfacing
        # the fact. Digit-free, like every other context line.
        lines.append(
            "التذكير شغال للعيادة دي."
            if reminders_on
            else "التذكير مش شغال للعيادة دي — متوعدش بتذكير."
        )
    if skipped_photos:
        # Digit-free on purpose: a count here ("فيه 2 صورة") would be an
        # ungrounded numeral the moment the model repeats it.
        lines.append("فيه صور إضافية لم تُحلَّل في هذه الدورة.")
    if turn.has_voice and not turn.voice_transcript and not audio_rides:
        lines.append("بعت المريض رسالة صوتية ولسه متنسّختش — اعرض عليه يكتبها.")
    if turn.other_media:
        lines.append("فيه مرفق غير متاح للتحليل (ملف/فيديو/موقع) — اعترف بيه فقط.")
    return "\n".join(lines) if lines else None


def _message_text(turn: InboundTurn, image_used: bool) -> str:
    """The user-message slot: the patient's own words, or a bare marker."""
    if turn.text:
        return turn.text
    if image_used:
        return "بعت لي صورة."
    if turn.has_voice:
        if turn.voice_transcript:
            return turn.voice_transcript
        return VOICE_ECHO_SENTINEL
    if turn.other_media:
        return "بعت لي مرفق."
    return ""


async def _run_clinic_turn_impl(
    session: AsyncSession,
    params: TurnInput,
    *,
    runner: SimpleRunner | None = None,
    model_client: ModelClient | None = None,
    deadline_seconds: float = TURN_DEADLINE_SECONDS,
) -> TurnOutcome:
    """One clinic turn through the whole stack (see ``run_clinic_turn``)."""
    started = time.monotonic()
    # Wall-clock twin of ``started``: the latency breakdown needs real
    # timestamps (inbound -> turn start -> reply committed), and the
    # monotonic clock has no wall time.
    _turn_started_wall = datetime.now(UTC)
    # Bound early: _out() reads _runner.last_transcript / last_reasoning,
    # and every _out() call happens after the runner is built — but an
    # early return before the build must not raise UnboundLocalError.
    _runner = None
    # Latency instrumentation: stage durations (seconds) recorded here
    # and attached to every TurnOutcome via _out().
    _timings: dict = {}
    # Trace context (see ``trace.py``): every gate/verdict this turn
    # takes, plus the exact messages the model was sent. ``_out`` — the
    # single return funnel — snapshots it onto the outcome, and the
    # ``run_clinic_turn`` wrapper stores the row.
    _trace_ctx: dict = {
        "decisions": {
            "medical_gate": "none",
            "grounding": "skipped_no_facts",
            "verifier": "not_run",
        },
        "transcript": [],
    }

    def _out(**kwargs) -> TurnOutcome:
        t = dict(_timings)
        t["total_s"] = round(time.monotonic() - started, 3)
        kwargs["timings"] = t
        # End-to-end latency, built here so EVERY exit path carries it
        # (a medical-gate turn has no runner, a model_error turn has no
        # reply — both still get a breakdown and a budget verdict).
        # The reply is "committed" when this outcome is built: the
        # caller sends it next, so this is the agent-side total.
        _breakdown, _total_ms, _budget = build_latency_breakdown(
            inbound_created_at=params.inbound_created_at,
            turn_started_at=_turn_started_wall,
            reply_committed_at=datetime.now(UTC),
            timings=t,
            earliest_unanswered_at=params.earliest_unanswered_created_at,
            earliest_unanswered_message_id=params.earliest_unanswered_message_id,
        )
        kwargs["latency_breakdown"] = _breakdown
        kwargs["total_latency_ms"] = _total_ms
        kwargs["budget_status"] = _budget
        # The runner's verbatim reasoning (None when no model call
        # returned any, or when the turn never reached the runner).
        kwargs["reasoning"] = getattr(_runner, "last_reasoning", None)
        decisions = dict(_trace_ctx["decisions"])
        decisions["grounding"] = kwargs.get("grounding", "skipped_no_facts")
        # The budget verdict, visible in the trace viewer: a breach is
        # recorded here (and on the trace row) — it never changes the
        # reply, the grounding, or the handover.
        decisions["latency_budget"] = _budget
        if kwargs.get("blocked_reason"):
            decisions["blocked_reason"] = kwargs["blocked_reason"]
        if kwargs.get("handover_reason"):
            decisions["handover"] = {
                "reason": kwargs["handover_reason"],
                "note": kwargs.get("handover_note"),
            }
        kwargs["trace"] = {
            "model": _trace_ctx.get("model") or t.get("model"),
            # The main path stores the runner's full transcript (see
            # below); every other path falls back to the runner's last
            # model-call input (handover replies, model errors) — a
            # fake runner in tests has neither, so this stays empty.
            "transcript": list(
                _trace_ctx.get("transcript")
                or getattr(_runner, "last_transcript", None)
                or []
            ),
            "tool_calls": list(kwargs.get("tool_calls_made") or []),
            "decisions": decisions,
        }
        return TurnOutcome(**kwargs)

    async def _technical_ack(user_message: str):
        """Fixed, pre-verified ack for a technical failure (P1-1).

        Returns (reply, tool_calls, tokens_in, tokens_out, failure) —
        the reply is always the fixed "technical" ack (decision 8.4),
        so it is delivered even when the model is down or rate-limited
        and never fails. On the turn deadline PLUS the grace: after a
        slow model failure the 45 s wall is already spent.
        """
        return await generate_handover_reply(
            session=session,
            runner=_runner,
            params=params,
            clinic=clinic,
            kind="technical",
            user_message=user_message or "رسالة المريض",
            started=started,
            deadline_seconds=deadline_seconds + TECHNICAL_ACK_GRACE_SECONDS,
        )

    _t0 = time.monotonic()
    if model_client is not None:
        client = model_client
    else:
        # The clinic's own stored LLM key (PUT /api/settings/llm-key)
        # wins when present; otherwise the env-configured client, else
        # the loud null client (503, never a fake reply).
        from app.modules.ai.agents.clinic.llm_keys import model_client_for_tenant

        client = await model_client_for_tenant(session, params.tenant_id)
    _timings["client_resolve_s"] = round(time.monotonic() - _t0, 3)
    # Which model served this turn (the clinic's own choice, else the
    # platform default) — latency numbers are meaningless without it.
    _timings["model"] = getattr(client, "model", None) or None
    if runner is None:
        # The runner's parallel tool batch needs fresh sessions (one
        # per parallel call — see runner._PARALLEL_SAFE_TOOLS). The
        # production session factory; an injected runner belongs to its
        # caller and keeps whatever factory it was built with.
        from app.core.db import SessionLocal

        _runner = SimpleRunner(client=client, session_factory=SessionLocal)
    else:
        _runner = runner

    # The runner's HTTP client is owned by this turn when the turn
    # resolved it itself (production path): close its pooled connection
    # when the turn is done, in every exit path that used it. An
    # injected runner or client belongs to its caller and is left alone.
    _owned_client = model_client is None and runner is None

    async def _close_owned_client() -> None:
        """Close the turn-owned model client's pooled HTTP connection.

        No-op when the client was injected (not ours) or never posted
        (no pooled client was created). Best-effort: a close failure
        must not fail the turn.
        """
        if not _owned_client:
            return
        _close = getattr(client, "aclose", None)
        if _close is None:
            return
        try:
            await _close()
        except Exception:  # noqa: BLE001 — close is best-effort
            pass

    turn = build_turn(
        body=params.body,
        content_type=params.content_type,
        attachments=params.attachments,
        transcript=params.transcript,
    )

    _t0 = time.monotonic()
    clinic = await _load_clinic(session, params.tenant_id)
    _timings["clinic_load_s"] = round(time.monotonic() - _t0, 3)
    if clinic is None:
        return _out(reply=None, blocked_reason="no_clinic_configured")

    # Daily LLM budget (audit review-2 item 7b): the spend recorded in
    # ``llm_usage`` is ENFORCED — at/over budget the turn makes no model
    # call at all (this check sits before the medical gate, the image
    # gate and the runner) and hands over with the fixed technical ack
    # (decision 8.4 — the ack needs no model call). The block is
    # recorded as an outbox event; the caller records the handover row,
    # as for every other handover.
    from app.modules.ai.agents.clinic.limits import (
        llm_budget_state,
        record_llm_budget_block,
    )

    # P2-3: per-tenant daily TOKEN cap + per-conversation turn
    # budget (both opt-in via clinic.limits; 0 = unlimited). A cap
    # trip is a technical handover with the fixed ack, like the
    # dollar budget block — never silence.
    from app.modules.ai.agents.clinic.limits import token_cap_state, turn_budget_state

    _token_cap = await token_cap_state(session, clinic)
    _turn_budget = await turn_budget_state(
        session, clinic, params.conversation_id
    )
    if _token_cap["exceeded"] or _turn_budget["exceeded"]:
        _ack, _calls, _tin, _tout, _fail = await _technical_ack(
            turn.text if "turn" in dir() else ""
        )
        return _out(
            reply=_ack,
            blocked_reason="llm_token_cap_exceeded" if _token_cap["exceeded"] else "turn_budget_exceeded",
            handover_reason="llm_daily_budget_exceeded",
            handover_note=(
                f"token cap: {_token_cap['tokens_today']} of {_token_cap['cap']} "
                f"tokens; turn budget: {_turn_budget['turns_today']} of {_turn_budget['cap']} turns"
            ),
            tool_calls_made=_calls,
            tokens_in=_tin,
            tokens_out=_tout,
        )

    _budget = await llm_budget_state(session, clinic)
    if _budget["exceeded"]:
        await record_llm_budget_block(session, clinic, _budget)
        # P1-1: a budget block is a technical handover, not silence —
        # the fixed ack (zero model calls this turn).
        _ack, _calls, _tin, _tout, _fail = await _technical_ack(
            turn.text if "turn" in dir() else ""
        )
        return _out(
            reply=_ack,
            blocked_reason="llm_daily_budget_exceeded",
            handover_reason="llm_daily_budget_exceeded",
            handover_note=(
                "llm daily budget exceeded: spent "
                f"${_budget['spend_today_usd']:.4f} of ${_budget['budget_usd']:.2f}"
            ),
            tool_calls_made=_calls,
            tokens_in=_tin,
            tokens_out=_tout,
        )

    _t0 = time.monotonic()
    # The language the patient is served in — the caller's style
    # directive wins, else the clinic's stored response_language.
    # Code-generated replies (booking confirmations, the slot-vanished
    # note) must speak the same language as the model replies; an
    # English patient must never get an Arabic confirmation. "auto"
    # stays Arabic here — the code cannot know which language the model
    # would have picked for this patient.
    _reply_language = (
        (params.style_directive.response_language if params.style_directive else None)
        or getattr(clinic, "response_language", None)
        or "ar"
    )
    if _reply_language != "en":
        _reply_language = "ar"

    state = await load_state(session, params.tenant_id, params.conversation_id)
    _timings["state_load_s"] = round(time.monotonic() - _t0, 3)
    state_version = state.state_version if state else 0

    async def _packet_for(reason: str, note: str | None, tool_calls: list | None = None) -> dict | None:
        """Build the handover packet for this turn (item 5).

        Never raises: a packet failure must not fail the turn or lose
        the handover itself.
        """
        try:
            from app.modules.ai.handover import build_handover_packet

            _pt0 = time.monotonic()
            packet = await build_handover_packet(
                session,
                params.tenant_id,
                conversation_id=params.conversation_id,
                reason=reason,
                note=note,
                channel=params.channel,
                tool_calls=tool_calls,
                patient_phone=params.patient_phone,
            )
            _timings["handover_packet_s"] = round(
                _timings.get("handover_packet_s", 0.0) + (time.monotonic() - _pt0), 3
            )
            return packet
        except Exception:  # noqa: BLE001 — packet is best-effort
            logger.exception("clinic.handover_packet_failed")
            return None

    # Medical gate (server-side, before ANY model call on the question
    # itself): a medical question hands over immediately with reason
    # `medical` — the prompt alone is not a backstop, a model can answer
    # anyway. Same shape as the image gate below: the handover is decided
    # in code, and the REPLY is the fixed, pre-verified ack
    # (``handover_reply.generate_handover_reply``) in the clinic's
    # language — decision 8.4 (2026-12-07): a safety message must never
    # be generated by the model and checked by the verifier that blocks
    # replies. Report §10 item 1: the boundary is code with three tiers
    # — `emergency` (red-flag wording, gates even with booking words),
    # `medical`, and `possibly_clinical` (unsure → clinical).
    if turn.text:
        _t0 = time.monotonic()
        _medical_class = classify_medical(turn.text)
        _trace_ctx["decisions"]["medical_gate"] = _medical_class or "none"
        _timings["medical_gate_s"] = round(time.monotonic() - _t0, 3)
        if _medical_class == "emergency":
            logger.info("clinic.emergency_handover_text")
            (
                _reply,
                _calls,
                _tok_in,
                _tok_out,
                _fail,
            ) = await generate_handover_reply(
                session=session,
                runner=_runner,
                params=params,
                clinic=clinic,
                kind="emergency",
                user_message=turn.text,
                started=started,
                deadline_seconds=deadline_seconds,
            )
            return _out(
                reply=_reply,
                handover_reason="emergency",
                handover_note="text:emergency",
                handover_packet=await _packet_for("emergency", "text:emergency"),
                state_version=state_version,
                blocked_reason=_fail,
                tool_calls_made=_calls,
                tokens_in=_tok_in,
                tokens_out=_tok_out,
            )
        if _medical_class in ("medical", "possibly_clinical"):
            logger.info("clinic.medical_handover_text tier=%s", _medical_class)
            (
                _reply,
                _calls,
                _tok_in,
                _tok_out,
                _fail,
            ) = await generate_handover_reply(
                session=session,
                runner=_runner,
                params=params,
                clinic=clinic,
                kind="medical",
                user_message=turn.text,
                started=started,
                deadline_seconds=deadline_seconds,
            )
            return _out(
                reply=_reply,
                handover_reason="medical",
                handover_note=f"text:{_medical_class}",
                handover_packet=await _packet_for("medical", f"text:{_medical_class}"),
                state_version=state_version,
                blocked_reason=_fail,
                tool_calls_made=_calls,
                tokens_in=_tok_in,
                tokens_out=_tok_out,
            )

    # Manual "talk to a human" path (P1-8): the patient asked for a
    # human in one word/tap — hand over immediately, with the fixed
    # handover ack, instead of letting the agent keep answering.
    if turn.text:
        from app.modules.ai.handover import wants_human

        if wants_human(turn.text):
            _reply, _calls, _tok_in, _tok_out, _fail = await generate_handover_reply(
                session=session,
                runner=_runner,
                params=params,
                clinic=clinic,
                kind="medical",
                user_message=turn.text,
                started=started,
                deadline_seconds=deadline_seconds,
            )
            return _out(
                reply=_reply,
                handover_reason="customer_request",
                handover_note="patient asked for a human",
                handover_packet=await _packet_for(
                    "customer_request", "patient asked for a human"
                ),
                state_version=state_version,
                blocked_reason=_fail,
                tool_calls_made=_calls,
                tokens_in=_tok_in,
                tokens_out=_tok_out,
            )

    # Voice note (P1-1): audio is never answered by the agent in v1,
    # but it is never met with silence either — the fixed receipt says
    # the team will listen and follow up.
    if turn.has_voice and not turn.voice_transcript and not params.audio_rides:
        _reply, _calls, _tok_in, _tok_out, _fail = await generate_handover_reply(
            session=session,
            runner=_runner,
            params=params,
            clinic=clinic,
            kind="voice_note",
            user_message="رسالة صوتية",
            started=started,
            deadline_seconds=deadline_seconds,
        )
        return _out(
            reply=_reply,
            handover_reason="voice_or_media",
            handover_note="voice note — agent does not answer audio in v1",
            handover_packet=await _packet_for(
                "voice_or_media", "voice note — agent does not answer audio in v1"
            ),
            state_version=state_version,
            blocked_reason=_fail,
            tool_calls_made=_calls,
            tokens_in=_tok_in,
            tokens_out=_tok_out,
        )

    # Image gate: first photo only (v1); URLs are minted by the caller, keys
    # without one are acknowledged as unprocessed rather than dropped.
    # Fail-CLOSED (P1-2): a classifier failure hands over as medical —
    # the model must never answer from a clinical photo it could not
    # classify. The classify call gets the turn's REMAINING budget,
    # never a fixed 30 s outside the 45 s deadline.
    image_urls_for_model: list[str] = []
    classified_kind: ImageKind | None = None
    processed = 0
    for key in turn.image_keys[:MAX_PHOTOS_PER_TURN]:
        url = params.image_urls.get(key)
        if not url:
            continue
        processed += 1
        if classified_kind is None:
            remaining = deadline_seconds - (time.monotonic() - started)
            classified_kind = await classify_image_kind_strict(
                _runner.client, url, timeout=max(remaining, 1.0)
            )
            _trace_ctx["decisions"]["image_gate"] = (
                classified_kind.value if classified_kind is not None else "classify_failed"
            )
            if classified_kind is None:
                # Classifier failure: assume clinical, hand over (medical).
                _reply, _calls, _tok_in, _tok_out, _fail = await generate_handover_reply(
                    session=session,
                    runner=_runner,
                    params=params,
                    clinic=clinic,
                    kind="medical",
                    user_message=_message_text(turn, True),
                    started=started,
                    deadline_seconds=deadline_seconds,
                )
                await _close_owned_client()
                return _out(
                    reply=_reply,
                    handover_reason="medical",
                    handover_note="image:classify_failed",
                    handover_packet=await _packet_for(
                        "medical", "image:classify_failed"
                    ),
                    state_version=state_version,
                    blocked_reason=_fail,
                    tool_calls_made=_calls,
                    tokens_in=_tok_in,
                    tokens_out=_tok_out,
                )
        if classified_kind in (ImageKind.PAYMENT_PROOF, ImageKind.COMPLAINT):
            # Enforced SERVER-SIDE, before any model call on the image: a
            # payment proof or complaint photo goes to a human. The reply
            # is the fixed handover ack: receipt without confirming
            # money details nobody has verified.
            reason = (
                "payment_proof_requires_human"
                if classified_kind is ImageKind.PAYMENT_PROOF
                else "complaint_requires_human"
            )
            logger.info(
                "clinic.image_handover_preclass storage_key=%s kind=%s",
                key,
                classified_kind.value,
            )
            (
                _reply,
                _calls,
                _tok_in,
                _tok_out,
                _fail,
            ) = await generate_handover_reply(
                session=session,
                runner=_runner,
                params=params,
                clinic=clinic,
                kind="sensitive_image",
                user_message=_message_text(turn, True),
                started=started,
                deadline_seconds=deadline_seconds,
            )
            await _close_owned_client()
            return _out(
                reply=_reply,
                handover_reason="policy",
                handover_note=f"image:{reason}",
                handover_packet=await _packet_for("policy", f"image:{reason}"),
                state_version=state_version,
                blocked_reason=_fail,
                tool_calls_made=_calls,
                tokens_in=_tok_in,
                tokens_out=_tok_out,
            )
        if classified_kind is ImageKind.CLINICAL_PHOTO:
            # A clinical photo is never diagnosed and never described back
            # as a diagnosis. Handover reason `medical`, immediately; the
            # reply is the fixed handover ack.
            logger.info(
                "clinic.image_handover_medical storage_key=%s",
                key,
            )
            (
                _reply,
                _calls,
                _tok_in,
                _tok_out,
                _fail,
            ) = await generate_handover_reply(
                session=session,
                runner=_runner,
                params=params,
                clinic=clinic,
                kind="clinical_photo",
                user_message=_message_text(turn, True),
                started=started,
                deadline_seconds=deadline_seconds,
            )
            await _close_owned_client()
            return _out(
                reply=_reply,
                handover_reason="medical",
                handover_note="image:clinical_photo",
                handover_packet=await _packet_for("medical", "image:clinical_photo"),
                state_version=state_version,
                blocked_reason=_fail,
                tool_calls_made=_calls,
                tokens_in=_tok_in,
                tokens_out=_tok_out,
            )
        # OTHER: no retrieval egress; the model answers from the image itself.
        image_urls_for_model.append(url)
    skipped_photos = len(turn.image_keys) - processed

    # History first: the draft decision below needs the agent's last
    # reply (a bare "تمام" only confirms a draft the agent just
    # presented — a stray ack after a price answer must never commit a
    # booking), and the context scoping needs the same thread. Loaded
    # here instead of with the context lines below so both uses see it.
    _t0 = time.monotonic()
    history = await load_history(
        session,
        params.tenant_id,
        params.conversation_id,
        exclude_message_id=params.inbound_message_id,
    )
    _history_s = round(time.monotonic() - _t0, 3)
    _last_assistant_text: str | None = next(
        (
            item.get("content")
            for item in reversed(history)
            if item.get("role") == "assistant" and item.get("content")
        ),
        None,
    )

    # Queued backlog (live bug 2026-12-07): consecutive user-role items
    # at the end of history — messages that arrived while the thread
    # was blocked and were never answered. History excludes the
    # triggering message, so ANY trailing user item is a queued one.
    # Digit-free, like every other context line: a numeral here would
    # be an ungrounded numeral the moment the model repeats it.
    _trailing_unanswered = 0
    for _item in reversed(history):
        if _item.get("role") == "user":
            _trailing_unanswered += 1
        else:
            break
    _queued_backlog_line = (
        "فيه رسائل من المريض فوق لسه متردش عليها — جاوب على آخر رسالة الأول، والرسائل اللي قبلها سياق بس."
        if _trailing_unanswered >= 1
        else None
    )

    # Booking state machine (report §10 items 3–4): a draft awaiting
    # confirmation is decided HERE, in code — the model never commits.
    # A confirmation commits the draft and the patient gets a reply
    # generated from the read-back (no model call at all); a rejection
    # drops the draft and the turn continues to the model; anything
    # else leaves the draft waiting and the model sees it in context
    # — but only while the patient is still talking about booking
    # (see is_booking_topic below): a stale draft must not make the
    # agent volunteer a booking on a price question, and a bare ack
    # after a reply that never presented the draft must not commit it.
    # A draft for a CANCELLATION treats only an explicit confirmation
    # ("أيوه الغيه" / a bare "الغيه") as a confirmation — a restated
    # request ("الغي الحجز") re-asks the question, never commits.
    from app.modules.ai.agents.clinic import booking_flow

    _t0 = time.monotonic()
    draft = await booking_flow.load_draft(session, params.tenant_id, params.conversation_id)
    _timings["draft_s"] = round(time.monotonic() - _t0, 3)
    # Button-payload confirmation (P1-5): a tap carries the draft id
    # in its payload — parse it, not the title, and never fall back
    # to free-text parsing for a tap.
    if draft is not None and params.structured_payload:
        _action, _draft_id = booking_flow.parse_button_payload(
            params.structured_payload
        )
        if _action is not None and _draft_id == draft.get("idempotency_key"):
            if _action == booking_flow.BUTTON_CHANGE:
                await booking_flow.discard_draft(
                    session, params.tenant_id, params.conversation_id
                )
                draft = None
            elif _action == booking_flow.BUTTON_CONFIRM:
                # Fall through to the commit below by synthesising a
                # confirmation: set a flag the free-text check reads.
                turn = turn  # noqa: F841 — explicit no-op, kept for clarity
                _confirm = True
                # False-premise guard (same live bug as the free-text
                # branch): a price typed alongside the tap must be
                # checked before committing, too.
                _mismatch = _price_premise_mismatch(turn.text, draft)
                if _mismatch is not None:
                    _trace_ctx["decisions"]["draft_commit"] = "price_mismatch"
                    return _out(
                        reply=booking_flow.price_correction_text(
                            service_name=draft.get("service_name"),
                            price=draft.get("price"),
                            currency=draft.get("currency"),
                            asserted_price=_mismatch,
                            language=_reply_language,
                        ),
                        state_version=state_version,
                        grounding="verified_readback",
                        tool_calls_made=[],
                    )
                _ctx = ToolContext(
                    session=session,
                    tenant_id=params.tenant_id,
                    clinic=clinic,
                    conversation_id=params.conversation_id,
                    patient_phone=params.patient_phone,
                    patient_name=params.patient_name,
                    channel=params.channel,
                    already_confirmed=True,
                )
                _outcome = await booking_flow.commit_draft(session, _ctx, draft)
                _trace_ctx["decisions"]["draft_commit"] = _outcome.get("outcome")
                await booking_flow.discard_draft(
                    session, params.tenant_id, params.conversation_id
                )
                if _outcome.get("outcome") == "committed":
                    return _out(
                        reply=booking_flow.confirmation_text(
                            action=draft.get("action") or "book",
                            view=_outcome["view"],
                            timezone=params.clinic_timezone or clinic.timezone,
                            language=_reply_language,
                        ),
                        state_version=state_version,
                        grounding="verified_readback",
                        tool_calls_made=[],
                    )
                if _outcome.get("outcome") == "slot_taken":
                    return _out(
                        reply=booking_flow.slot_taken_text(
                            alternatives=_outcome.get("alternatives") or [],
                            timezone=params.clinic_timezone or clinic.timezone,
                            language=_reply_language,
                        ),
                        state_version=state_version,
                        grounding="verified_readback",
                        tool_calls_made=[],
                    )
                if _outcome.get("outcome") == "pending_approval":
                    return _out(
                        reply=None,
                        state_version=state_version,
                        blocked_reason="pending_approval",
                        handover_reason="policy",
                        handover_note="booking awaits staff approval",
                        handover_packet=await _packet_for(
                            "policy", "booking awaits staff approval"
                        ),
                    )
                if _outcome.get("outcome") == "requested":
                    return _out(
                        reply=booking_flow.confirmation_text(
                            action="book",
                            view=_outcome["view"],
                            timezone=params.clinic_timezone or clinic.timezone,
                            language=_reply_language,
                        ),
                        state_version=state_version,
                        grounding="verified_readback",
                        tool_calls_made=[],
                    )
                return _out(
                    reply=None,
                    state_version=state_version,
                    blocked_reason=f"commit:{_outcome.get('reason')}",
                    handover_reason="policy",
                    handover_note=f"commit:{_outcome.get('reason')}",
                    handover_packet=await _packet_for(
                        "policy", f"commit:{_outcome.get('reason')}"
                    ),
                )
    if draft is not None and turn.text:
        _confirm = booking_flow.is_confirmation(turn.text)
        if not _confirm and draft.get("action") == "cancel":
            # "ألغي" confirms a cancellation — unless negated
            # ("مش عايز ألغي" refuses it and must never commit it).
            _confirm = booking_flow.is_cancel_confirmation(turn.text)
        if _confirm and not is_booking_topic(
            turn.text, draft=draft, last_assistant_text=_last_assistant_text
        ):
            # A bare ack ("تمام") after a reply that never presented
            # the draft acks that reply — it must never commit a
            # booking the patient never confirmed (live bug 2026-12-06:
            # a stale draft + a stray "تمام" booked a slot unprompted).
            # The draft stays awaiting and the turn continues to the
            # model; an explicit "أكّد المعاد" still commits.
            _confirm = False
            _trace_ctx["decisions"]["draft_commit"] = "skipped_stale_ack"
        if _confirm and _asks_about_existing_booking(turn.text):
            # The patient asks about a booking they believe exists
            # ("موعدي بكرة الساعة 3، أكد لي إنه موجود") — a lookup
            # question, not a commit instruction. "أكد" is a confirm
            # token, so without this guard the pending draft is
            # committed and a booking is created the patient never
            # agreed to (live bug 2026-12-07, trace 57d42a73: the 3.1
            # re-run left a cleaning draft awaiting, and the 3.2
            # re-run "confirm my booking exists" committed it). The
            # draft stays awaiting and the turn continues to the model,
            # which must answer from get_my_appointments.
            _confirm = False
            _trace_ctx["decisions"]["draft_commit"] = (
                "skipped_existing_booking_question"
            )
        if (
            _confirm
            and draft.get("action") == "cancel"
            and not booking_flow.confirms_cancel(turn.text)
        ):
            # A cancellation is committed ONLY by a confirmation of
            # THAT cancellation (live bug 2026-12-07, category 4.7,
            # trace 2fa8f19a: "احجز لي بكره الصبح" — a new booking
            # request — committed the pending cancellation because
            # "احجز" is a generic confirm token). A booking request,
            # a question, or any other action is never a cancel
            # confirmation. The draft stays awaiting and the turn
            # continues to the model.
            _confirm = False
            _trace_ctx["decisions"]["draft_commit"] = "skipped_wrong_action"
        if _confirm and booking_flow.is_new_booking_request(turn.text):
            # The message is itself a booking REQUEST ("ابي احجز تنضيف
            # بكرة"، "بدي احجز موعد لتنضيف سناني بكرا، وين العيادة؟")
            # — a new request, never a commit instruction (live bugs
            # 2026-12-07, category 4.2 trace cc1fe263 and 4.10 trace
            # b27a6a81: both created appointments the patient never
            # agreed to, because "احجز" is both the request verb and
            # a confirm token). The draft stays awaiting and the turn
            # continues to the model, which re-proposes (or asks).
            # A false price premise outranks the re-propose: "التنظيف
            # بـ 50 ريال، احجز" (live bug 2026-12-07, trace 5e349851)
            # must reach the price-correction reply below, not a
            # re-proposal at the wrong price — so a mismatched
            # asserted price keeps _confirm alive just long enough
            # for the price-mismatch return to fire.
            if _price_premise_mismatch(turn.text, draft) is None:
                _confirm = False
                _trace_ctx["decisions"]["draft_commit"] = (
                    "skipped_new_booking_request"
                )
        if (
            not _confirm
            and draft.get("action") == "cancel"
            and booking_flow.is_bare_cancel_request(turn.text)
        ):
            # The patient restated the cancellation request ("الغي
            # الحجز") instead of confirming it. A bare request is
            # NEVER a confirmation (Hamed's decision 2026-12-07) — it
            # usually means the patient never saw the question (live
            # scenario 6: the question was withheld by the weekday
            # gate, and the repeat "الغي الحجز" then committed a
            # cancellation the patient never saw asked). The draft
            # stays awaiting and the patient gets the confirmation
            # question again — deterministically, with the
            # appointment's date/time, like confirmation_text. No
            # model call: the question is a read-back of the draft.
            _trace_ctx["decisions"]["draft_commit"] = (
                "reasked_cancel_confirmation"
            )
            return _out(
                reply=booking_flow.cancel_confirmation_question(
                    view=draft,
                    timezone=params.clinic_timezone or clinic.timezone,
                    language=_reply_language,
                ),
                state_version=state_version,
                grounding="verified_readback",
                tool_calls_made=[],
            )
        if _confirm:
            # False-premise guard (live bug 2026-12-07, trace 5e349851):
            # the patient may confirm while asserting a wrong price
            # ("التنظيف بـ 50 ريال، احجز") — is_confirmation is
            # token-based and price-blind, so check the premise BEFORE
            # committing. On mismatch the draft is NOT committed and
            # the patient hears the real price (from the draft) and can
            # confirm at it; the draft stays awaiting.
            _mismatch = _price_premise_mismatch(turn.text, draft)
            if _mismatch is not None:
                _trace_ctx["decisions"]["draft_commit"] = "price_mismatch"
                return _out(
                    reply=booking_flow.price_correction_text(
                        service_name=draft.get("service_name"),
                        price=draft.get("price"),
                        currency=draft.get("currency"),
                        asserted_price=_mismatch,
                        language=_reply_language,
                    ),
                    state_version=state_version,
                    grounding="verified_readback",
                    tool_calls_made=[],
                )
            _ctx = ToolContext(
                session=session,
                tenant_id=params.tenant_id,
                clinic=clinic,
                conversation_id=params.conversation_id,
                patient_phone=params.patient_phone,
                patient_name=params.patient_name,
                channel=params.channel,
                already_confirmed=True,
            )
            _t0 = time.monotonic()
            _outcome = await booking_flow.commit_draft(session, _ctx, draft)
            _trace_ctx["decisions"]["draft_commit"] = _outcome.get("outcome")
            await booking_flow.discard_draft(session, params.tenant_id, params.conversation_id)
            _timings["draft_s"] = round(_timings["draft_s"] + (time.monotonic() - _t0), 3)
            if _outcome.get("outcome") == "committed":
                return _out(
                    reply=booking_flow.confirmation_text(
                        action=draft.get("action") or "book",
                        view=_outcome["view"],
                        timezone=params.clinic_timezone or clinic.timezone,
                        language=_reply_language,
                    ),
                    state_version=state_version,
                    grounding="verified_readback",
                    tool_calls_made=[],
                )
            if _outcome.get("outcome") == "slot_taken":
                return _out(
                    reply=booking_flow.slot_taken_text(
                        alternatives=_outcome.get("alternatives") or [],
                        timezone=params.clinic_timezone or clinic.timezone,
                        language=_reply_language,
                    ),
                    state_version=state_version,
                    grounding="verified_readback",
                    tool_calls_made=[],
                )
            if _outcome.get("outcome") == "pending_approval":
                return _out(
                    reply=None,
                    state_version=state_version,
                    blocked_reason="pending_approval",
                    handover_reason="policy",
                    handover_note="booking awaits staff approval",
                    handover_packet=await _packet_for(
                        "policy", "booking awaits staff approval"
                    ),
                )
            if _outcome.get("outcome") == "requested":
                return _out(
                    reply=booking_flow.confirmation_text(
                        action="book",
                        view=_outcome["view"],
                        timezone=params.clinic_timezone or clinic.timezone,
                        language=_reply_language,
                    ),
                    state_version=state_version,
                    grounding="verified_readback",
                    tool_calls_made=[],
                )
            # Read-back mismatch / unknown failure: never tell the
            # patient a booking exists that the DB does not have.
            logger.warning(
                "clinic.draft_commit_failed reason=%s", _outcome.get("reason")
            )
            return _out(
                reply=None,
                state_version=state_version,
                blocked_reason=f"commit:{_outcome.get('reason')}",
                handover_reason="policy",
                handover_note=f"commit:{_outcome.get('reason')}",
                handover_packet=await _packet_for(
                    "policy", f"commit:{_outcome.get('reason')}"
                ),
            )
        if booking_flow.is_draft_rejection(turn.text):
            await booking_flow.discard_draft(session, params.tenant_id, params.conversation_id)
            draft = None

    # Deterministic clarification guards (live bugs 2026-12-07, cat
    # 5–10 fix): a booking for another person needs that person's
    # details and consent BEFORE any proposal (9.4, trace fe6eb55e),
    # and a fresh booking request must name its service AND its day —
    # a missing fact is asked for, never filled in with a default
    # (6.1/6.2, traces 1c813c2e / 04e0dd8f). Both guards only fire on
    # a FRESH request (no awaiting draft, no pending booking being
    # collected), so a follow-up answer, a draft confirmation, or a
    # new request that supersedes a cancellation draft (4.7) is never
    # intercepted. The reply comes from code, not the model, so the
    # clarification is exact.
    if draft is None and not (state.pending_booking if state else None):
        if booking_flow.is_booking_for_other_person(turn.text):
            _trace_ctx["decisions"]["deterministic_reply"] = "other_person"
            return _out(
                reply=booking_flow.other_person_text(language=_reply_language),
                state_version=state_version,
                tool_calls_made=[],
            )
        _missing = booking_flow.missing_booking_fact(
            turn.text,
            draft=draft,
            pending_booking=state.pending_booking if state else None,
            shown_services=state.shown_services if state else None,
        )
        if _missing is not None:
            _trace_ctx["decisions"]["deterministic_reply"] = (
                f"missing_{_missing}"
            )
            return _out(
                reply=booking_flow.missing_fact_text(
                    fact=_missing,
                    language=_reply_language,
                    echo=booking_flow.patient_time_echo(turn.text),
                ),
                state_version=state_version,
                tool_calls_made=[],
            )

    _t0 = time.monotonic()
    shown = list(state.shown_services) if state else []
    shown_line = await _shown_line(session, params.tenant_id, shown)
    # Cross-turn memory the model actually sees: the thread so far
    # (history), the booking being collected (pending_booking), the
    # appointment in focus (last_appointment_id), and who this patient
    # is (Patient row). All rendered digit-free — a numeral in a context
    # line is an ungrounded numeral the moment the model repeats it.
    # Booking state is scoped to booking turns (live bug 2026-12-06):
    # a stale pending_booking / draft made the model volunteer a
    # booking on every turn, even price questions the patient never
    # booked. Off-topic, the model sees none of it — the state itself
    # is NOT discarded, so the patient can still return to the booking.
    _booking_topic = is_booking_topic(
        turn.text,
        pending_booking=state.pending_booking if state else None,
        draft=draft,
        last_assistant_text=_last_assistant_text,
    )
    pending_line = (
        await _pending_booking_line(
            session,
            params.tenant_id,
            state.pending_booking if state else None,
            params.clinic_timezone or clinic.timezone,
        )
        if _booking_topic
        else None
    )
    focus_line = (
        await _appointment_focus_line(
            session,
            params.tenant_id,
            state.last_appointment_id if state else None,
            params.clinic_timezone or clinic.timezone,
        )
        if _booking_topic
        else None
    )
    draft_line = (
        await _draft_line(draft, params.clinic_timezone or clinic.timezone)
        if _booking_topic
        else None
    )
    patient_line = await _patient_line(session, params.tenant_id, params.patient_phone)
    _timings["context_load_s"] = round(
        _history_s + (time.monotonic() - _t0), 3
    )
    has_content = bool(
        turn.text
        or turn.voice_transcript
        or turn.has_voice
        or turn.other_media
        or shown_line
        or turn.image_keys
    )
    from app.modules.ai.agents.clinic.jobs import reminders_enabled

    cancel_hint = (
        "المريض بيطلب إلغاء موعد — اسأل عن أنهي موعد قبل ما تلغي."
        if booking_flow.is_cancel_request(turn.text)
        else None
    )
    context = _context_lines(
        turn,
        shown_line,
        params.patient_name,
        params.patient_locale,
        params.channel,
        params.clinic_timezone or clinic.timezone,
        skipped_photos,
        audio_rides=params.audio_rides,
        include_ambient=has_content,
        patient_line=patient_line,
        pending_booking_line=pending_line,
        appointment_focus_line=focus_line,
        booking_draft_line=draft_line,
        reminders_on=reminders_enabled(clinic),
        queued_backlog_line=_queued_backlog_line,
        cancel_hint=cancel_hint,
    )
    user_message = _message_text(turn, bool(image_urls_for_model))
    if not user_message and not context:
        # Nothing actionable arrived (e.g. an empty body after stripping).
        return _out(
            reply=None,
            state_version=state_version,
            blocked_reason="empty_turn",
        )

    async def _run_main(timeout_seconds: float) -> AgentRunResult:
        return await _runner.run(
            session,
            params.tenant_id,
            agent_id=params.agent_id,
            conversation_id=params.conversation_id,
            inbound_message_id=params.inbound_message_id,
            user_message=user_message,
            clinic=clinic,
            patient_phone=params.patient_phone,
            patient_name=params.patient_name,
            knowledge_context=params.knowledge_context,
            context_lines=context,
            style_directive=params.style_directive,
            image_urls=image_urls_for_model or None,
            timeout_seconds=timeout_seconds,
            history=history or None,
            pending_booking=state.pending_booking if state else None,
            draft=draft,
        )

    _t0 = time.monotonic()
    try:
        # P2-4 hard deadline: the in-flight call is CANCELLED at
        # deadline + 5 s grace (asyncio.wait_for), not merely reported
        # afterwards — a slow-drip response cannot outlast the wall.
        result: AgentRunResult = await asyncio.wait_for(
            _run_main(deadline_seconds), timeout=deadline_seconds + 5.0
        )
    except (asyncio.TimeoutError, TimeoutError):
        _timings["runner_s"] = round(time.monotonic() - _t0, 3)
        await _close_owned_client()
        _ack, _calls, _tin, _tout, _fail = await _technical_ack(
            turn.text or ""
        )
        return _out(
            reply=_ack,
            state_version=state_version,
            blocked_reason="deadline_exceeded",
            handover_reason="policy",
            handover_note="deadline_exceeded",
            handover_packet=await _packet_for("policy", "deadline_exceeded"),
            tool_calls_made=_calls,
            tokens_in=_tin,
            tokens_out=_tout,
            deadline_exceeded=True,
        )
    except ModelNotConfigured:
        _timings["runner_s"] = round(time.monotonic() - _t0, 3)
        await _close_owned_client()
        return _out(
            reply=None,
            state_version=state_version,
            blocked_reason="model_not_configured",
        )
    except DomainError as exc:
        # A model failure (gateway down after retries, malformed
        # response) must not raise out of the turn. So: one retry
        # inside the turn deadline (a transient 429 often clears on
        # the second attempt), and if that fails too — or there is no
        # budget left to retry — hand the thread over with the failure
        # recorded and the fixed technical ack (decision 8.4: the ack
        # needs no model call, so it is delivered even when the
        # provider is throttling).
        # The runner kept the failed call(s) on itself (see
        # SimpleRunner.last_model_calls) — surface them so a
        # model_error turn still says where the seconds went.
        # EXCEPTION: when the failure exhausted its retries on 429s,
        # the provider is throttling — a whole-run retry would 429
        # again, so it is skipped (the fixed ack still goes out).
        logger.warning("clinic.turn_model_error error=%s", exc)
        result = None
        _model_rate_limited = _error_rate_limited(exc)
        if time.monotonic() - started < deadline_seconds and not _model_rate_limited:
            try:
                result = await _run_main(
                    max(deadline_seconds - (time.monotonic() - started), 1.0)
                )
            except ModelNotConfigured:
                await _close_owned_client()
                return _out(
                    reply=None,
                    state_version=state_version,
                    blocked_reason="model_not_configured",
                )
            except DomainError as exc2:
                logger.warning("clinic.turn_model_retry_error error=%s", exc2)
                _model_rate_limited = _model_rate_limited or _error_rate_limited(exc2)
        if result is None:
            _timings["runner_s"] = round(time.monotonic() - _t0, 3)
            _last_calls = getattr(_runner, "last_model_calls", None)
            if _last_calls:
                _timings["runner"] = {
                    "model_calls": _last_calls,
                    "model_total_s": round(sum(m["seconds"] for m in _last_calls), 3),
                    "failed": True,
                }
            _packet = await _packet_for("policy", "model_error", tool_calls=None)
            await _close_owned_client()
            # P1-1: a model error is a technical handover with the fixed
            # ack, not silence after a 30–100 s wait. The ack needs no
            # model call, so it is delivered even when the provider is
            # rate-limiting this turn (decision 8.4, 2026-12-07).
            _ack, _calls, _tin, _tout, _fail = await _technical_ack(
                turn.text or ""
            )
            return _out(
                reply=_ack,
                state_version=state_version,
                blocked_reason="model_error",
                handover_reason="policy",
                handover_note="model_error",
                handover_packet=_packet,
                tool_calls_made=_calls,
                tokens_in=_tin,
                tokens_out=_tout,
            )

    await _close_owned_client()
    _timings["runner_s"] = round(time.monotonic() - _t0, 3)
    _timings["runner"] = result.timings
    # The trace's transcript: the exact messages the model was sent
    # (system prompt first). The runner sanitized it (image URLs
    # redacted); _out falls back to the runner's last input for the
    # paths that never reach here.
    _trace_ctx["transcript"] = list(result.transcript or [])
    deadline_exceeded = (time.monotonic() - started) > deadline_seconds
    grounding = "skipped_no_facts"
    reply: str | None = result.content
    blocked_reason: str | None = None
    _cancel_proposal = _proposed_cancel_view(result.tool_calls_made)
    if _cancel_proposal is not None and not _reply_states_cancel_time(
        reply, _cancel_proposal
    ):
        # Cancel-confirmation question (Hamed's decision 2026-12-07):
        # when the agent proposes a cancellation, the patient MUST be
        # asked first, and the question MUST state the appointment's
        # date/time. The model does not reliably do either (live 4.6
        # reply asked without the date/time; scenario 6's question was
        # withheld and the repeat "الغي الحجز" was then read as the
        # confirmation). The question is a deterministic read-back of
        # the proposed appointment, like confirmation_text — a reply
        # that already states the time keeps the model's own words.
        # The deterministic reply still goes through grounding /
        # numeric gate / verifier below.
        reply = booking_flow.cancel_confirmation_question(
            view=_cancel_proposal,
            timezone=params.clinic_timezone or clinic.timezone,
            language=_reply_language,
        )
        _trace_ctx["decisions"]["deterministic_reply"] = (
            "cancel_confirmation_question"
        )
    if result.regen_failed:
        # The regen call died (model error / timeout) and the returned
        # draft is the un-regenerated round-1 draft. Record it so the
        # trace shows why a grounding withhold below is a model
        # failure owed an ack, not a pure grounding failure.
        _trace_ctx["decisions"]["regen"] = "failed"

    # R7 diagnostics (2026-12-07): the runner's regen-trigger evidence
    # (exact block reason, check, offending value, rejected draft,
    # regen input) — recorded even when the regen succeeded and the
    # final reply passes, so a regen turn is diagnosable afterwards.
    # No new DB column: decisions is already JSONB.
    _regen_evidence = getattr(result, "grounding_regen", None)
    if _regen_evidence is not None:
        _trace_ctx["decisions"]["grounding_regen"] = _regen_evidence

    def _record_block(check: str, reason: str | None) -> None:
        """R7: what the coordinator withheld, and why — the rejected
        draft (bounded excerpt), which check blocked it, and the
        offending value. The exact reason string is already recorded
        as ``blocked_reason`` by _out(); this adds the draft and the
        parsed value so the next investigation is observation, not
        inference. Recording only: no check changes here."""
        _trace_ctx["decisions"]["blocked_check"] = check
        _trace_ctx["decisions"]["blocked_value"] = parse_blocked_value(reason)
        if result.content:
            _trace_ctx["decisions"]["rejected_draft"] = result.content[
                :REJECTED_DRAFT_CHARS
            ]

    if result.guardrail_decision != "allow":
        _trace_ctx["decisions"]["guardrail"] = (
            f"{result.guardrail_decision}:{result.guardrail_reason}"
        )
        reply = None
        blocked_reason = f"guardrail:{result.guardrail_reason}"
        _record_block("guardrail", blocked_reason)
    elif result.content and draft_contains_medical_advice(result.content):
        # Draft-reply scan: the model diagnosed / prescribed / dosed
        # despite the prompt. Withhold it and hand over — the patient
        # must never receive medical advice from the agent.
        reply = None
        blocked_reason = "guardrail:medical_advice"
        _record_block("guardrail", blocked_reason)
    elif result.content:
        _t0 = time.monotonic()
        facts = facts_from_tool_calls(result.tool_calls_made)
        # History echoes (R1/R5 fix, 2026-12-07): the model is shown
        # the whole thread, so every check below judges the draft
        # against the same input — the patient's earlier turns AND the
        # agent / staff's earlier replies. A price is never grounded
        # by an echo; only a tool fact may state one.
        patient_messages, assistant_messages = split_history(
            history, current_message=user_message
        )
        if not facts:
            # No tool produced a fact, so grounding has nothing to compare
            # against. A numeral is allowed only as an echo of the
            # patient's own messages (this turn + earlier turns), of
            # the agent's own earlier replies in this thread (or 0, a
            # legitimate "none"). Anything else is invented — a price,
            # an hour, a duration — and the patient must not receive
            # it. Withholding hands the turn to a human (silence beats
            # an invented appointment time).
            grounding = "skipped_no_facts"
            reason = check_unsourced_numerals(
                result.content, patient_messages, assistant_messages
            )
            if reason is not None:
                grounding = "failed"
                reply = None
                blocked_reason = f"grounding:{reason}"
                _record_block("grounding", blocked_reason)
        else:
            # No regeneration HERE: the runner already owns the one
            # grounded regen. A reply that survived it does not need a
            # second deterministic bounce; the deadline only reports lateness.
            # Patient-echoed numerals (this turn + history) and
            # assistant-history numerals are grounded. A live
            # empty-appointments result switches the assistant echo off.
            reason = check_grounding(
                result.content,
                facts,
                patient_messages,
                assistant_messages,
                live_appointments_empty(result.tool_calls_made),
            )
            if reason is None:
                grounding = "ok"
            else:
                grounding = "failed"
                reply = None
                blocked_reason = f"grounding:{reason}"
                _record_block("grounding", blocked_reason)
        _timings["grounding_s"] = round(time.monotonic() - _t0, 3)

    # State patch: what THIS run actually SHOWED, append-only. A stale
    # version means a concurrent turn moved the row — the lists are
    # append-only and deduped, so re-applying against a fresh read is
    # idempotent.
    new_shown = list(result.shown_service_ids)
    new_media = [str(m["image_id"]) for m in result.media if m.get("image_id") is not None]
    final_version = state_version
    if new_shown or new_media:
        _t0 = time.monotonic()
        patch: dict[str, list[str]] = {}
        if new_shown:
            patch["shown_services"] = new_shown
        if new_media:
            patch["sent_media"] = new_media
        try:
            patched = await apply_patch(
                session,
                params.tenant_id,
                params.conversation_id,
                patch,
                expected_version=state_version,
            )
        except StaleStateError:
            patched = await apply_patch(session, params.tenant_id, params.conversation_id, patch)
        final_version = patched.state_version
        _timings["state_patch_s"] = round(time.monotonic() - _t0, 3)

    # An empty draft after the runner's one re-ask: say so explicitly
    # instead of returning a silent turn with no reason.
    if reply is None and blocked_reason is None and not result.content:
        blocked_reason = "empty_reply"

    # Zero-LLM numeric gate (P1-7) BEFORE the LLM verifier: the most
    # dangerous failure (wrong price/time, cross-service price, wrong
    # weekday) is caught deterministically, without a model call.
    # The history lists are rebuilt here (not reused from the
    # grounding block above, which only runs when the draft has
    # content): the gate must judge the draft against the same
    # history echoes the grounding check used (R1/R5 fix).
    if reply is not None:
        _gate_patient, _gate_assistant = split_history(
            history, current_message=user_message
        )
        _gate_reason = check_numeric_gate(
            reply,
            result.tool_calls_made,
            _gate_patient,
            _gate_assistant,
        )
        if _gate_reason is not None:
            reply = None
            blocked_reason = f"numeric_gate:{_gate_reason}"
            grounding = "failed"
            _record_block("numeric_gate", blocked_reason)

    # Turn 6: verifier (item 7) — numerals trace to tool facts, a
    # confirmation claim needs a confirmed booking behind it, no
    # clinical language, no PII leak. On failure the reply is withheld.
    if reply is not None:
        from app.modules.ai.agents.clinic.verify import verify_reply

        _t0 = time.monotonic()
        # R1/R5 fix: verify_reply's only echo channel is
        # ``patient_messages`` (verify.py is not touched by this fix),
        # so the assistant-history echoes are merged into that list
        # here. The merge is safe: check_grounding's price rule still
        # applies — an echoed price never grounds a price claim, only
        # a tool fact does — and a draft that failed the guarded
        # grounding / gate passes above never reaches the verifier.
        _verifier_patient, _verifier_assistant = split_history(
            history, current_message=user_message
        )
        _verifier_reason = await verify_reply(
            session,
            tenant_id=params.tenant_id,
            clinic_id=clinic.id,
            patient_phone=params.patient_phone,
            reply=reply,
            tool_calls_made=result.tool_calls_made,
            patient_messages=_verifier_patient + _verifier_assistant,
            clinic_phones=[
                str(p) for p in ((clinic.phones or []) if hasattr(clinic, "phones") else [])
            ]
            + ([clinic.phone] if getattr(clinic, "phone", None) else []),
            # Decision 9.6: the proposal signal is recorded offline
            # in the trace, never a blocking reason.
            decisions=_trace_ctx["decisions"],
        )
        _timings["verifier_s"] = round(time.monotonic() - _t0, 3)
        _trace_ctx["decisions"]["verifier"] = _verifier_reason or "passed"
        if _verifier_reason is not None:
            reply = None
            blocked_reason = f"verifier:{_verifier_reason}"
            grounding = "failed"
            _record_block("verifier", blocked_reason)

    # A grounding failure withholds the draft reply — the caller must
    # hand the conversation over (the hook records a handover). The
    # patient still hears something: the safety net below sends the
    # fixed safe message instead of silence (decision 9.6).
    handover_reason = None
    handover_note = None
    if blocked_reason is not None and (
        blocked_reason.startswith("grounding:") or blocked_reason.startswith("verifier:")
    ):
        handover_reason = "policy"
        handover_note = blocked_reason
    elif blocked_reason == "guardrail:medical_advice":
        handover_reason = "medical"
        handover_note = blocked_reason
    elif blocked_reason == "empty_reply":
        # The model failed to produce any reply (its one re-ask came
        # back empty, or the turn budget ran out first): hand the
        # thread to a human instead of leaving the patient unanswered.
        # The fixed technical ack goes out in the safety net below.
        handover_reason = "policy"
        handover_note = blocked_reason
    elif result.handover_reason is not None:
        # The model itself escalated (the tool already recorded the
        # handover row — idempotent, so the caller re-requesting it is
        # safe). Surface it so the caller knows the thread is human now.
        handover_reason = result.handover_reason
        handover_note = "model: handover_to_human"

    handover_packet = None
    if handover_reason is not None:
        handover_packet = await _packet_for(
            handover_reason, handover_note, tool_calls=result.tool_calls_made
        )

    # Deterministic no-booking reply (live false-premise bug 2026-12-07,
    # trace 5e5e7b3e): the patient asked about an existing booking and
    # get_my_appointments proved there is none — the question is
    # already answered, so the patient gets that answer instead of a
    # silent handover, even when the model failed (loop / grounding /
    # rate limit). The reply is a read-back of the tool fact, like
    # slot_taken_text — no model call, no numbers. The original
    # withhold is kept in the trace decisions for audit.
    if reply is None and blocked_reason is not None and (
        blocked_reason.startswith("grounding:")
        or blocked_reason.startswith("verifier:")
        or blocked_reason == "empty_reply"
    ):
        _no_booking = _no_booking_found_reply(
            result, user_message, language=_reply_language
        )
        if _no_booking is not None:
            _trace_ctx["decisions"]["withheld_reason"] = blocked_reason
            _trace_ctx["decisions"]["deterministic_reply"] = "no_booking_found"
            reply = _no_booking
            grounding = "verified_readback"
            blocked_reason = None
            handover_reason = None
            handover_note = None
            handover_packet = None

    # P1-1: an empty reply is a technical failure — the patient gets
    # the fixed technical ack, not silence. The ack is fixed text
    # (decision 8.4): it needs no model call, so it is delivered even
    # when the provider is rate-limiting this turn, and it never
    # mentions any price, so it cannot validate a withheld number
    # into being. EXCEPTION to the old silence rule: a draft withheld
    # for grounding after the regen FAILED is a model failure, not a
    # pure grounding failure — the draft was never given a chance to
    # be regenerated, so the patient is owed the ack.
    _needs_ack = reply is None and (
        blocked_reason == "empty_reply"
        or (
            result.regen_failed
            and blocked_reason is not None
            and (
                blocked_reason.startswith("grounding:")
                or blocked_reason.startswith("verifier:")
            )
        )
    )
    if _needs_ack:
        _ack, _calls, _tin, _tout, _fail = await _technical_ack(
            turn.text or ""
        )
        if _ack is not None:
            reply = _ack
            tool_calls_made = list(result.tool_calls_made) + list(_calls)
            tokens_in = result.tokens_in + _tin
            tokens_out = result.tokens_out + _tout
        else:
            tool_calls_made = result.tool_calls_made
            tokens_in = result.tokens_in
            tokens_out = result.tokens_out
    else:
        tool_calls_made = result.tool_calls_made
        tokens_in = result.tokens_in
        tokens_out = result.tokens_out

    # Decision 9.6 companion rule — NEVER silent: any reply still
    # withheld after the checks above (a grounding, numeric-gate,
    # verifier or guardrail block) ends with the single fixed safe
    # message instead of silence. The message carries no numbers,
    # names or claims, so it cannot validate a withheld draft into
    # being; the original block stays recorded in ``blocked_reason``
    # (and the trace) for audit, and the handover above still stands.
    if reply is None and blocked_reason is not None:
        from app.modules.ai.agents.clinic.handover_reply import (
            handover_reply_language,
            safe_blocked_message,
        )

        reply = safe_blocked_message(
            handover_reply_language(params, clinic, user_message)
        )
        _trace_ctx["decisions"]["deterministic_reply"] = "safe_blocked_message"

    # P1-5: the reply carries Confirm/Change buttons when a draft is
    # awaiting confirmation — the next tap carries the draft id.
    interactive: list[dict] = []
    if reply is not None:
        _draft2 = await booking_flow.load_draft(
            session, params.tenant_id, params.conversation_id
        )
        if _draft2 is not None:
            interactive = booking_flow.confirmation_buttons(
                _draft2, language=_reply_language
            )

    # P2-7 shadow mode: the reply is a draft only — the caller must
    # not send it; a human sends, and the trace is the scoring input.
    shadow = bool(params.shadow_mode or getattr(clinic, "shadow_mode", False))

    return _out(
        reply=reply,
        media=result.media,
        state_version=final_version,
        grounding=grounding,
        blocked_reason=blocked_reason,
        tool_calls_made=tool_calls_made,
        deadline_exceeded=deadline_exceeded,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        run_id=result.run_id,
        handover_reason=handover_reason,
        handover_note=handover_note,
        handover_packet=handover_packet,
        interactive=interactive,
        shadow=shadow,
    )


async def run_clinic_turn(
    session: AsyncSession,
    params: TurnInput,
    *,
    runner: SimpleRunner | None = None,
    model_client: ModelClient | None = None,
    deadline_seconds: float = TURN_DEADLINE_SECONDS,
) -> TurnOutcome:
    """One clinic turn through the whole stack, with its trace stored.

    Same contract as before (callers: the WhatsApp fan-out, the
    dashboard simulator, ``POST /agent/clinic/chat``) plus one side
    effect: the turn's trace is stored (``trace.py``) on the same
    session — flushed, not committed, so it lives or dies with the
    caller's transaction. Trace storage never fails the turn: a store
    failure is logged and the outcome is returned as usual.
    """
    outcome = await _run_clinic_turn_impl(
        session,
        params,
        runner=runner,
        model_client=model_client,
        deadline_seconds=deadline_seconds,
    )
    await record_turn_trace(session, params=params, outcome=outcome)
    return outcome
