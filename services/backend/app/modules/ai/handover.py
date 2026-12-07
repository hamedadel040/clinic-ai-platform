"""Handover writer — local shim of ``app.modules.ai.handover``.

``request_human_takeover`` is the ONE writer the model, the ingest
pipeline and the clinic agent all funnel through: one open handover row
per conversation (idempotent — a second call reuses the open row), the
conversation moves to ``waiting_human``, and an outbox event is
recorded so a future worker can notify staff. A retried run converges
on the same row instead of duplicating the handover.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, String, Text, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.events.writer import add_outbox_event
from app.core.model_kit import TenantMixin, TimestampMixin
from app.modules.conversations.models import Conversation


class Handover(TenantMixin, TimestampMixin, Base):
    """An open escalation of one conversation to human staff."""

    __tablename__ = "handovers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    reason: Mapped[str] = mapped_column(String(63), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(31), nullable=False, default="open")
    #: Closed-loop handover (P1-8): when a human ACCEPTED the handover
    #: (and who), so an escalation is not complete when a message is
    #: sent. SLA: staff are expected to accept within
    #: ``HANDOVER_ACCEPT_SLA_MINUTES``; unaccepted handovers surface in
    #: the dashboard (see ``list_unaccepted_handovers``).
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Handover packet (report §10 item 5): identity + verification
    #: status, transcript, filled slots, what was done, why, priority,
    #: channel/window status — the JSON the staff member needs to take
    #: over without re-asking the patient anything.
    packet: Mapped[dict | None] = mapped_column(JSON, nullable=True)


async def request_human_takeover(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    conversation_id: uuid.UUID,
    reason: str,
    note: str | None = None,
    packet: dict | None = None,
) -> bool:
    """Record (or reuse) an open handover for the conversation.

    Returns True when a handover is open afterwards. Never raises for a
    duplicate: the open row is reused. ``packet`` (report §10 item 5)
    is stored on the row when the caller built one; a later call that
    reuses the open row does not overwrite an existing packet.
    """
    existing = (
        await session.execute(
            select(Handover).where(
                Handover.tenant_id == tenant_id,
                Handover.conversation_id == conversation_id,
                Handover.status == "open",
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if packet is not None and existing.packet is None:
            existing.packet = packet
        return True

    handover = Handover(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        reason=reason,
        note=note,
        status="open",
        packet=packet,
    )
    session.add(handover)
    conversation = (
        await session.execute(
            select(Conversation).where(
                Conversation.tenant_id == tenant_id, Conversation.id == conversation_id
            )
        )
    ).scalar_one_or_none()
    if conversation is not None and conversation.status != "closed":
        conversation.status = "waiting_human"
    await add_outbox_event(
        session,
        aggregate_type="conversation",
        aggregate_id=conversation_id,
        event_type="conversation.handover_requested",
        tenant_id=tenant_id,
        payload={"reason": reason, "note": note},
        producer="handover",
    )
    return True


#: Priority of a handover, decided by rules from the reason — the
#: staff member triages by this, not by arrival order.
HANDOVER_PRIORITY = {
    "emergency": "urgent",
    "medical": "high",
    "complaint": "high",
    "complex_problem": "normal",
    "missing_data": "normal",
    "customer_request": "normal",
    "policy": "normal",
    "voice_or_media": "normal",
}


def handover_priority(reason: str) -> str:
    """Rules-based priority for a handover reason."""
    return HANDOVER_PRIORITY.get(reason, "normal")


async def is_within_business_hours(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    clinic_id: uuid.UUID | None = None,
    timezone: str | None = None,
    working_hours: list | None = None,
) -> bool:
    """True when the clinic is open right now (clinic-local time).

    A handover outside hours is still recorded — the failed-escalation
    fallback (item 5) tells the patient when to expect a callback
    instead of leaving them unanswered. No working hours configured
    means "always open" (do not strand a patient on missing config).
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    hours = working_hours
    tz_name = timezone or "Asia/Riyadh"
    if hours is None and clinic_id is not None:
        from app.modules.ai.agents.clinic.models import Clinic

        clinic = (
            await session.execute(
                select(Clinic).where(
                    Clinic.tenant_id == tenant_id, Clinic.id == clinic_id
                )
            )
        ).scalar_one_or_none()
        if clinic is not None:
            hours = clinic.working_hours
            tz_name = clinic.timezone or tz_name
    if not hours:
        return True
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 — a bad tz string degrades to Riyadh
        tz = ZoneInfo("Asia/Riyadh")
    now = datetime.now(tz)
    for entry in hours:
        if int(entry.get("weekday", -1)) != now.weekday():
            continue
        try:
            from datetime import time as _time

            open_at = _time.fromisoformat(str(entry["open"]))
            close_at = _time.fromisoformat(str(entry["close"]))
        except (KeyError, ValueError):
            continue
        return open_at <= now.time() <= close_at
    return False


async def build_handover_packet(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    conversation_id: uuid.UUID,
    reason: str,
    note: str | None = None,
    channel: str | None = None,
    tool_calls: list | None = None,
    patient_phone: str | None = None,
    limit: int = 20,
) -> dict:
    """Assemble the handover packet (report §10 item 5).

    Everything a staff member needs to take over without re-asking the
    patient: identity + verification status, the transcript, the slots
    already collected (pending booking / awaiting draft), what the agent
    did, why it handed over, priority, and the channel + WhatsApp-window
    status. Verification is honest about what it is: the phone is the
    channel identifier, not a verified identity (identity verification
    is P1 item 14) — ``verification_status`` says ``phone_only``.
    """
    from datetime import UTC, datetime, timedelta

    from app.modules.ai.agents.clinic.models import Patient
    from app.modules.ai.agents.clinic.state import load_state
    from app.modules.conversations.models import Conversation, Message

    packet: dict = {
        "reason": reason,
        "note": note,
        "priority": handover_priority(reason),
        "channel": channel,
        "verification_status": "phone_only",
    }
    conversation = (
        await session.execute(
            select(Conversation).where(
                Conversation.tenant_id == tenant_id, Conversation.id == conversation_id
            )
        )
    ).scalar_one_or_none()
    phone = patient_phone or ""
    name = None
    if conversation is not None:
        # The Conversation row carries no identity columns — the
        # patient's name/phone live on the Customer row it points to.
        from app.modules.customers.models import Customer

        customer = await session.get(Customer, conversation.customer_id)
        if customer is not None:
            phone = phone or customer.phone or ""
            name = customer.name
    if phone:
        packet["patient"] = {"phone": phone, "name": name}
        patient = (
            await session.execute(
                select(Patient).where(
                    Patient.tenant_id == tenant_id, Patient.phone == phone
                )
            )
        ).scalar_one_or_none()
        if patient is not None:
            packet["patient"]["registered_name"] = patient.name
            packet["patient"]["visits"] = patient.visits or 0
    # Transcript: the last N messages, oldest first.
    rows = (
        await session.execute(
            select(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.conversation_id == conversation_id,
            )
            .order_by(Message.created_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    packet["transcript"] = [
        {
            "direction": row.direction,
            "sender_type": row.sender_type,
            "body": row.body,
        }
        for row in reversed(rows)
    ]
    # Filled slots: the booking being collected + any awaiting draft.
    state = await load_state(session, tenant_id, conversation_id)
    if state is not None:
        if state.pending_booking:
            packet["pending_booking"] = state.pending_booking
        draft = (state.state or {}).get("booking_draft")
        if isinstance(draft, dict):
            packet["booking_draft"] = draft
        if state.last_appointment_id is not None:
            packet["last_appointment_id"] = str(state.last_appointment_id)
    # What the agent did this turn.
    if tool_calls:
        packet["tool_calls"] = [
            {"name": call.get("name"), "status": call.get("status")}
            for call in tool_calls
        ]
    # WhatsApp window: the 24-hour window opens from the last inbound
    # message; a closed window means staff must use a template (or a
    # new conversation) to reach the patient.
    last_inbound = next(
        (row for row in rows if row.direction == "inbound"), None
    )
    window_open = False
    window_until = None
    if last_inbound is not None and last_inbound.created_at is not None:
        created = last_inbound.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        window_until = created + timedelta(hours=24)
        window_open = datetime.now(UTC) <= window_until
    packet["window_open"] = window_open
    packet["window_until"] = window_until.isoformat() if window_until else None
    return packet


#: SLA for a human to accept a handover (minutes). Past it, the
#: handover is overdue and the fallback (re-notify staff) applies.
HANDOVER_ACCEPT_SLA_MINUTES = 15

#: 3-way escalation router (P1-8, Fin-style): escalate now / offer to
#: escalate / let the agent answer. The middle option is what keeps
#: ambiguous chats out of "bot purgatory".
ESCALATION_ROUTES = ("escalate_now", "offer_escalation", "answer")


def route_escalation(*, reason: str, ambiguous: bool = False) -> str:
    """Which escalation route a turn takes.

    Medical/emergency/policy failures escalate now; an ambiguous
    problem (the model is unsure, the patient is frustrated but the
    question is answerable) OFFERS escalation instead of stranding
    the patient; everything else lets the agent answer.
    """
    if reason in ("emergency", "medical", "policy"):
        return "escalate_now"
    if ambiguous:
        return "offer_escalation"
    return "answer"


#: Words/phrases by which a patient asks for a human, in dialect
#: (P1-8 manual "talk to a human" path — one tap/word, always visible).
#: Matching is TOKEN-based, never substring: the old substring test
#: fired "موظف" inside "موظفة استقبال" (live bug 2026-12-07,
#: category 7.6, trace fe8f9091 — a compliment to the receptionist
#: handed the thread over and the patient heard nothing). A job title
#: is not a request for a human.
_HUMAN_REQUEST_SINGLE = frozenset(
    (
        "موظف",
        "انسان",
        "إنسان",
        "بشري",
    )
)
_HUMAN_REQUEST_PHRASES = (
    ("عايز", "اكلم", "حد"),
    ("عايز", "أكلم", "حد"),
    ("كلم", "حد"),
    ("حد", "من", "الفريق"),
    ("talk", "to", "a", "human"),
    ("speak", "to", "a", "human"),
    ("human", "please"),
    ("real", "person"),
)

#: Punctuation that splits words (plain string ops — no regex).
#: The apostrophe is NOT a separator, so "don't" stays one token.
_HUMAN_WORD_SEPARATORS = set(
    " \t\n\r.,!؟?;:()[]{}<>\"«»-–—/\\|*_`#،"
)


def _human_tokens(text: str) -> list[str]:
    """Lowercased word tokens of a message, regex-free."""
    tokens: list[str] = []
    current: list[str] = []
    for ch in (text or "").strip().lower():
        if ch in _HUMAN_WORD_SEPARATORS:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _human_norm_token(token: str) -> str:
    """A token with glued prefixes stripped (article + clitics).

    "الموظف" -> "موظف", "لموظف" -> "موظف", "والموظف" -> "موظف".
    "موظفة" stays "موظفة" (≠ "موظف") — the job title never matches.
    """
    stem = token
    for prefix in ("وال", "بال", "فال", "كال", "لل", "و", "ب", "ل", "ف", "ك"):
        if stem.startswith(prefix) and len(stem) - len(prefix) >= 2:
            stem = stem[len(prefix):]
            break
    if stem.startswith("ال") and len(stem) > 3:
        stem = stem[2:]
    return stem


def wants_human(text: str | None) -> bool:
    """True when the patient explicitly asks to talk to a human.

    Whole-word / whole-phrase matching only: a single word matches
    when the token (or its prefix-stripped form) equals it, and a
    phrase matches as a contiguous run of normalized tokens. "موظفة
    استقبال" (a compliment to the receptionist) does not match
    "موظف"; "أبي أكلم موظف" does.
    """
    if not text:
        return False
    tokens = _human_tokens(text)
    if not tokens:
        return False
    normed = [_human_norm_token(token) for token in tokens]
    if any(token in _HUMAN_REQUEST_SINGLE for token in tokens) or any(
        stem in _HUMAN_REQUEST_SINGLE for stem in normed
    ):
        return True
    for phrase in _HUMAN_REQUEST_PHRASES:
        width = len(phrase)
        normed_phrase = tuple(_human_norm_token(word) for word in phrase)
        if any(
            tuple(normed[start : start + width]) == normed_phrase
            or tuple(tokens[start : start + width]) == phrase
            for start in range(len(tokens) - width + 1)
        ):
            return True
    return False


async def accept_handover(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    accepted_by: str | None = None,
) -> bool:
    """Record a human accepting an open handover (closed loop, P1-8).

    Returns True when an open handover was accepted. The handover
    stays recorded (status ``accepted``) so acceptance rate is
    measurable; the conversation is left for the human.
    """
    from datetime import UTC, datetime

    row = (
        await session.execute(
            select(Handover).where(
                Handover.tenant_id == tenant_id,
                Handover.conversation_id == conversation_id,
                Handover.status == "open",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    row.status = "accepted"
    row.accepted_at = datetime.now(UTC)
    row.accepted_by = accepted_by
    return True


async def list_unaccepted_handovers(
    session: AsyncSession, *, tenant_id: uuid.UUID
) -> list:
    """Open handovers nobody has accepted yet (P1-8 dashboard surface).

    Sorted oldest first — the ones past the SLA are the ones that
    need the fallback (re-notify staff).
    """
    rows = (
        await session.execute(
            select(Handover).where(
                Handover.tenant_id == tenant_id,
                Handover.status == "open",
            ).order_by(Handover.created_at.asc())
        )
    ).scalars().all()
    return list(rows)


def handover_is_overdue(row) -> bool:
    """True when an open handover is past its acceptance SLA."""
    from datetime import UTC, datetime, timedelta

    created = row.created_at
    if created is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return datetime.now(UTC) - created > timedelta(minutes=HANDOVER_ACCEPT_SLA_MINUTES)
