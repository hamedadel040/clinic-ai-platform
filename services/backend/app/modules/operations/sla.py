"""SLA service — local shim of ``app.modules.operations.sla``.

First-response clock only (the inbox's §46 clock): ``start`` opens it
on the first inbound message, ``mark_met`` closes it on the first
staff/AI reply. Both are idempotent no-ops when no clock is running.
The deadline is ``now + settings.sla_first_response_minutes`` — the
platform's per-tenant SLA policy does not exist here yet.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.operations.models import SlaEvent

_FIRST_RESPONSE = "first_response"


class SlaService:
    """Minimal first-response SLA clock for the inbox."""

    @staticmethod
    async def start(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        conversation_id: uuid.UUID,
        channel: str | None = None,
    ) -> None:
        """Open the first-response clock if none is running."""
        existing = (
            await session.execute(
                select(SlaEvent).where(
                    SlaEvent.tenant_id == tenant_id,
                    SlaEvent.conversation_id == conversation_id,
                    SlaEvent.kind == _FIRST_RESPONSE,
                    SlaEvent.status == "open",
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return
        minutes = get_settings().sla_first_response_minutes
        session.add(
            SlaEvent(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                kind=_FIRST_RESPONSE,
                status="open",
                deadline_at=datetime.now(UTC) + timedelta(minutes=minutes),
            )
        )

    @staticmethod
    async def mark_met(
        session: AsyncSession, tenant_id: uuid.UUID, *, conversation_id: uuid.UUID
    ) -> None:
        """Close the running first-response clock (a reply was sent)."""
        event = (
            await session.execute(
                select(SlaEvent)
                .where(
                    SlaEvent.tenant_id == tenant_id,
                    SlaEvent.conversation_id == conversation_id,
                    SlaEvent.kind == _FIRST_RESPONSE,
                    SlaEvent.status == "open",
                )
                .order_by(SlaEvent.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if event is None:
            return
        event.status = "met"
        event.met_at = datetime.now(UTC)
