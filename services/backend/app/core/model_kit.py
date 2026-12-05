"""Model mixins — local shim of the platform's ``app.core.model_kit``.

Same column names the copied inbox models expect: every table is
tenant-scoped (``tenant_id``), timestamped, and optionally workspace-scoped
(``workspace_id``, read by the inbox read model).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base  # noqa: F401  (ensures SQLite type compilers register first)


class TenantMixin:
    """Tenant scope: every row belongs to exactly one tenant."""

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True
    )


class TimestampMixin:
    """Created/updated timestamps (UTC)."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class AppendOnlyCreatedAtMixin:
    """Created timestamp only — rows are never updated in place."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class WorkspaceScopeMixin:
    """Optional workspace scope inside a tenant (NULL = tenant-wide)."""

    workspace_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
