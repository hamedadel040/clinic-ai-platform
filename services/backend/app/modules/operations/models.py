"""SLA models — local shim of the platform's SLA tables.

``sla_events`` is the table the inbox read model joins (``se.kind`` /
``se.status`` / ``se.deadline_at``) and the SLA clock the inbox service
starts on first inbound and marks met on first staff/AI reply.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import TenantMixin, TimestampMixin


class SlaEvent(TenantMixin, TimestampMixin, Base):
    """One SLA clock for one conversation (kind ``first_response`` here)."""

    __tablename__ = "sla_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(31), nullable=False, default="first_response")
    status: Mapped[str] = mapped_column(String(31), nullable=False, default="open")
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    met_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
