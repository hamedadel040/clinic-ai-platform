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

from sqlalchemy import String, Text, select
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


async def request_human_takeover(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    conversation_id: uuid.UUID,
    reason: str,
    note: str | None = None,
) -> bool:
    """Record (or reuse) an open handover for the conversation.

    Returns True when a handover is open afterwards. Never raises for a
    duplicate: the open row is reused.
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
        return True

    handover = Handover(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        reason=reason,
        note=note,
        status="open",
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
