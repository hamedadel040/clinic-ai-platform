"""Identity models — local shim of the platform's ``app.modules.identity.models``.

Minimal tables the copied inbox code reads: ``tenants`` (lifecycle
state, checked by the SSE stream auth), ``users`` (active flag +
``auth_version``, checked by the same), and ``tenant_users``
(membership, checked by stream auth and the assign route).

DEV AUTH NOTE (audit §3c, fixed 2026-12-05): ``deps.py`` now builds the
``TenantContext`` from a verified Bearer staff token (DB-backed user +
membership + role-derived permissions); the ``X-Tenant-Id`` /
``X-User-Id`` / ``X-Role`` / ``X-Permissions`` headers are ignored.
These tables are consulted by that auth path, by the SSE stream auth,
and by the assign route.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import TimestampMixin


class Tenant(TimestampMixin, Base):
    """A workspace/tenant. ``lifecycle_state`` gates API use (see ``deps``)."""

    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lifecycle_state: Mapped[str] = mapped_column(String(31), nullable=False, default="active")


class User(TimestampMixin, Base):
    """A staff user (global, not tenant-scoped)."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    full_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # PBKDF2-HMAC-SHA256 hash (see app.core.security.hash_password); NULL
    # for users created before password auth existed (they must reset).
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Platform admin (dashboard ``role == "admin"``): sees all clinics.
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    auth_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Password-reset token: only its SHA-256 is stored (never the token).
    reset_token_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reset_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class TenantUser(Base):
    """Membership of a user in a tenant."""

    __tablename__ = "tenant_users"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", name="uq_tenant_users_tenant_user"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    role_code: Mapped[str | None] = mapped_column(String(63), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    #: Moves on every role change (desktop delta sync reads staff off
    #: this watermark — a membership used to carry only ``created_at``,
    #: so a role change was invisible to any ``since`` filter).
    #: Nullable in the database for rows created before the column
    #: existed (migration 011); new rows always get a value.
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class StaffInvitation(TimestampMixin, Base):
    """An emailed invitation to join a clinic's staff.

    Created by a clinic owner / platform admin; the invitee accepts it on
    the dashboard's ``/register?invite=<token>`` page, which creates (or
    links) their account and adds the ``tenant_users`` membership with the
    invited role (manager/reception — never owner, never platform admin).
    Only the token's SHA-256 is stored, never the token; a pending
    invitation expires after 7 days. One pending invitation per
    (tenant, email): re-inviting refreshes the token instead of duplicating.
    """

    __tablename__ = "staff_invitations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_staff_invitation_tenant_email"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    clinic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    role_code: Mapped[str] = mapped_column(String(63), nullable=False, default="reception")
    # SHA-256 of the one-time token (see app.core.security.hash_reset_token).
    token_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invited_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
