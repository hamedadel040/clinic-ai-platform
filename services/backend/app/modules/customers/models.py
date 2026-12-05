"""Customer models — local shim of the platform's customers tables.

Minimal shapes the copied inbox code touches:

* ``customers`` — ``id`` / ``tenant_id`` / ``name`` / ``phone`` (the
  inbox read model joins these two columns).
* ``customer_identities`` — one row per (tenant, customer, channel)
  with the provider-scoped handle in ``external_id`` and provider
  extras (username, avatar key, BSUID type) in ``extra`` — the read
  model reads ``extra->>'username'`` / ``extra->>'avatar_key'`` for
  Instagram rows.
"""

from __future__ import annotations

import uuid

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import TenantMixin, TimestampMixin


class Customer(TenantMixin, TimestampMixin, Base):
    """A customer (patient in clinic terms) — one row per person per tenant."""

    __tablename__ = "customers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(31), nullable=True)


class CustomerIdentity(TenantMixin, TimestampMixin, Base):
    """One channel handle for a customer (WhatsApp number, PSID, ...)."""

    __tablename__ = "customer_identities"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "channel", "external_id", name="uq_customer_identities_tenant_channel_ext"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    channel: Mapped[str] = mapped_column(String(31), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extra: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
