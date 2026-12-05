"""Outbox writer — local shim of the platform's ``app.core.events.writer``.

``add_outbox_event`` appends one row to the local ``outbox_events``
table in the caller's transaction (the copied code commits/flushes
after calling). Mark-and-fact commit together, exactly as the inbox
relies on: the event row lands in the same transaction as the message
row that earned it.

There is NO consumer in this assembly yet — rows accumulate for a
future worker (AI hook, SLA worker, notification fan-out) to drain.
That is a known gap, documented in README.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, JSON, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import AppendOnlyCreatedAtMixin, TenantMixin


class OutboxEvent(TenantMixin, AppendOnlyCreatedAtMixin, Base):
    """One durable domain event waiting for a consumer."""

    __tablename__ = "outbox_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    aggregate_type: Mapped[str] = mapped_column(String(63), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(127), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    producer: Mapped[str | None] = mapped_column(String(63), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


async def add_outbox_event(
    session: AsyncSession,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    event_type: str,
    tenant_id: uuid.UUID,
    payload: dict | None = None,
    producer: str | None = None,
    aggregate_version: int | None = None,
) -> None:
    """Append an outbox row to the session (caller commits).

    ``aggregate_version`` is accepted and ignored: the platform's
    writer records it, but this table has no version column — and the
    only callers that pass it are the ingest paths for append-only
    message rows, whose version is always 1 by construction (§153).
    Refusing the kwarg made every inbound ingest crash (the worker-side
    ``process_webhook_event`` could never complete a message).
    """
    session.add(
        OutboxEvent(
            tenant_id=tenant_id,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            event_type=event_type,
            payload=payload or {},
            producer=producer,
        )
    )
