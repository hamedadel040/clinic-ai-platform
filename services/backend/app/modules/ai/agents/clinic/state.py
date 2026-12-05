"""Conversation state engine — the state the SYSTEM owns.

Ported from the store customer agent's ``state.py`` (same mechanism,
clinic keys). The model PROPOSES a state patch; this module DECIDES
what a patch may change and applies it atomically against
``state_version`` (optimistic concurrency). The patch vocabulary is
CLOSED:

* ``{"shown_services": [service_id, ...]}`` — appends, deduplicated, order kept
* ``{"sent_media": [image_id, ...]}`` — appends, deduplicated, order kept

Anything else is rejected loudly (a hallucinated key must not silently
become state), and neither list ever SHRINKS through a patch — forgetting
is a staff operation, not a model whim.

Two more keys exist on the row but are NEVER patch keys — they are set
server-side only (see ``set_pending_booking`` / ``set_last_appointment``):

* ``pending_booking`` — the booking being collected across turns
  (``{service_id, doctor_id, starts_at}``). Replaced, not appended,
  when the patient changes their mind — the one deliberate exception
  to append-only, and a server-side decision.
* ``last_appointment_id`` — the appointment in focus (cancel/reschedule
  follow-ups). Set from tool results, never from the model.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.models import ConversationAgentState

_ALLOWED_PATCH_KEYS = frozenset({"shown_services", "sent_media"})


class StaleStateError(DomainError):
    """The patch was cut against an older state_version — re-read and retry."""


def _validate_patch(patch: dict) -> dict[str, list[str]]:
    """Return the normalized patch or raise; unknown keys fail loudly."""
    if not isinstance(patch, dict):
        raise DomainError("state patch must be a dict")
    unknown = set(patch) - _ALLOWED_PATCH_KEYS
    if unknown:
        raise DomainError(f"unknown state patch keys: {sorted(unknown)}")
    normalized: dict[str, list[str]] = {}
    for key, value in patch.items():
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise DomainError(f"state patch {key} must be a list of strings")
        normalized[key] = value
    return normalized


def _append_dedupe(current: list, additions: list[str]) -> tuple[list, bool]:
    """Append without duplicates, preserving order. True when anything grew."""
    merged = list(current or [])
    grew = False
    for item in additions:
        if item not in merged:
            merged.append(item)
            grew = True
    return merged, grew


async def load_state(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> ConversationAgentState | None:
    """The conversation's state row, or None when no turn touched it yet."""
    return (
        await session.execute(
            select(ConversationAgentState).where(
                ConversationAgentState.tenant_id == tenant_id,
                ConversationAgentState.conversation_id == conversation_id,
            )
        )
    ).scalar_one_or_none()


async def apply_patch(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    patch: dict,
    *,
    expected_version: int | None = None,
) -> ConversationAgentState:
    """Apply a validated patch and bump ``state_version``.

    Creates the row on first touch (version 1). With ``expected_version``,
    a row whose version moved underneath the caller raises StaleStateError
    instead of silently overwriting — the caller re-reads and re-decides.
    A patch that adds nothing new is a NO-OP: the version does not move,
    because a version bump is a claim that state changed.
    """
    normalized = _validate_patch(patch)
    state = await load_state(session, tenant_id, conversation_id)
    if state is None:
        if expected_version is not None and expected_version != 0:
            raise StaleStateError("state row appeared to exist (version given) but is absent")
        state = ConversationAgentState(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            state={},
            shown_services=[],
            sent_media=[],
            state_version=0,
        )
        session.add(state)

    if expected_version is not None and state.state_version != expected_version:
        raise StaleStateError(
            f"state_version moved: expected {expected_version}, found {state.state_version}"
        )

    grew = False
    for key, additions in normalized.items():
        merged, key_grew = _append_dedupe(getattr(state, key), additions)
        if key_grew:
            setattr(state, key, merged)
            grew = True
    if grew:
        state.state_version += 1
    return state


async def _ensure_state(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> ConversationAgentState:
    """Load the state row, creating it on first touch (version 0)."""
    state = await load_state(session, tenant_id, conversation_id)
    if state is None:
        state = ConversationAgentState(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            state={},
            shown_services=[],
            sent_media=[],
            state_version=0,
        )
        session.add(state)
        await session.flush()
    return state


async def set_pending_booking(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    pending: dict | None,
) -> ConversationAgentState:
    """Server-side only: replace the booking being collected (or clear it)."""
    state = await _ensure_state(session, tenant_id, conversation_id)
    state.pending_booking = pending
    return state


async def set_last_appointment(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    appointment_id: uuid.UUID | None,
) -> ConversationAgentState:
    """Server-side only: set the appointment in focus from a tool result."""
    state = await _ensure_state(session, tenant_id, conversation_id)
    state.last_appointment_id = appointment_id
    return state


#: Key of the booking draft inside the state's free-form JSON dict
#: (report §10 item 3 — the propose→confirm→commit state machine).
_BOOKING_DRAFT_KEY = "booking_draft"


async def set_booking_draft(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    draft: dict | None,
) -> ConversationAgentState:
    """Server-side only: store (or clear, with None) the awaiting-confirmation draft."""
    state = await _ensure_state(session, tenant_id, conversation_id)
    data = dict(state.state or {})
    if draft is None:
        data.pop(_BOOKING_DRAFT_KEY, None)
    else:
        data[_BOOKING_DRAFT_KEY] = draft
    state.state = data
    return state


async def get_booking_draft(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> dict | None:
    """The conversation's stored booking draft, if any (any status)."""
    state = await load_state(session, tenant_id, conversation_id)
    if state is None:
        return None
    draft = (state.state or {}).get(_BOOKING_DRAFT_KEY)
    return draft if isinstance(draft, dict) else None


async def clear_booking_draft(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> ConversationAgentState:
    """Server-side only: drop the booking draft."""
    return await set_booking_draft(session, tenant_id, conversation_id, None)
