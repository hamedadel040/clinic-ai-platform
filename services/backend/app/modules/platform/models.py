"""Platform models — local shim of ``app.modules.platform.models``.

Minimal tables the copied inbox ingest reads/writes:

* ``integrations`` — one row per connected channel (``provider`` +
  ``kind="channel"``), holding ``credentials``/``config`` JSON (API keys,
  tokens, page ids) and ``webhook_health`` bookkeeping. Channel
  credentials come from these rows (seeded via the API/DB, never from
  code) — see ``channel_access.channel_credentials_config``.
* ``webhook_events`` — raw provider webhook deliveries and their retry state.
* ``idempotency_keys`` — scope+key dedupe for ingest (7-day expiry).
* ``inbound_message_dedupe`` — (tenant, channel account, provider
  message id) dedupe, separate from the idempotency keys.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import AppendOnlyCreatedAtMixin, TenantMixin, TimestampMixin


class Integration(TenantMixin, TimestampMixin, Base):
    """A connected external service — here: a channel (WhatsApp/Meta/...)."""

    __tablename__ = "integrations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(63), nullable=False)
    kind: Mapped[str] = mapped_column(String(31), nullable=False, default="channel")
    status: Mapped[str] = mapped_column(String(31), nullable=False, default="active")
    credentials: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    webhook_health: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class WebhookEvent(TenantMixin, TimestampMixin, Base):
    """One provider webhook delivery and its processing state."""

    __tablename__ = "webhook_events"
    # S10 replay guard: the (provider, external_event_id) pair is the
    # identity of one signed delivery. Declared here so create_all builds
    # it on fresh databases (and the SQLite test DB); migration 012
    # creates the same-named unique index on existing databases.
    __table_args__ = (
        UniqueConstraint(
            "provider", "external_event_id",
            name="uq_webhook_events_provider_external",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(63), nullable=False)
    event_type: Mapped[str | None] = mapped_column(String(127), nullable=True)
    processing_status: Mapped[str] = mapped_column(String(31), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # §24 quarantine: why the last processing attempt failed (NULL = never
    # failed). Written by IngestService.mark_webhook_event_failed; the
    # column was missing from the model/migration, so any failed webhook
    # event crashed its own quarantine path — the worker drain needs it.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # S10 replay guard (see routers/webhooks.py _ingest_one): sha256 of the
    # signed delivery bytes. NULL for rows written before this column
    # existed; the unique index treats NULLs as distinct, so old rows never
    # collide with each other or with a real digest.
    external_event_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Whether the provider signature verified. Always True for stored rows:
    # an invalid signature is refused before the insert ever runs.
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class IdempotencyKey(AppendOnlyCreatedAtMixin, Base):
    """Scope+key dedupe record for ingest (expires after 7 days)."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (UniqueConstraint("scope", "key", name="uq_idempotency_scope_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    scope: Mapped[str] = mapped_column(String(255), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    response: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InboundMessageDedupe(TimestampMixin, Base):
    """(tenant, channel account, provider message id) — ingest dedupe."""

    __tablename__ = "inbound_message_dedupe"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "channel_account_id",
            "external_message_id",
            name="uq_inbound_dedupe_tenant_account_message",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    channel_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_message_id: Mapped[str] = mapped_column(String(255), nullable=False)
