"""Audit log — local shim of the platform's ``app.core.audit``.

``write_audit_row`` appends one row to the local ``audit_logs`` table.
The caller owns the transaction (the copied code flushes/commits after
calling); this function only adds the row.
"""

from __future__ import annotations

import uuid

from sqlalchemy import String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import AppendOnlyCreatedAtMixin, TenantMixin


class AuditLog(TenantMixin, AppendOnlyCreatedAtMixin, Base):
    """One audited staff action."""

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    action: Mapped[str] = mapped_column(String(127), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(63), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # Free-text detail (dashboard AuditLog.details), e.g. "name, specialty".
    details: Mapped[str | None] = mapped_column(Text, nullable=True)


async def write_audit_row(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
) -> None:
    """Append an audit row to the session (caller commits)."""
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
        )
    )
