"""Customer service — local shim of ``app.modules.customers.service``.

Only the three methods the copied inbox ingest/profile code calls:

* ``find_by_identity`` — customer for a (channel, provider handle).
* ``get_or_create_by_identity`` — same, creating the customer +
  identity rows when missing (a first-time WhatsApp/Messenger visitor
  has no row yet). A bare handle becomes the placeholder name — the
  profile service replaces it when the provider profile is fetched.
* ``channel_identity`` — the identity row itself (callers read ``.extra``).
* ``get_for_tenant`` — one customer by id (profile service).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.customers.models import Customer, CustomerIdentity


class CustomerService:
    """Minimal customer identity resolution for the inbox ingest."""

    @staticmethod
    async def find_by_identity(
        session: AsyncSession, tenant_id: uuid.UUID, channel: str, external_id: str
    ) -> Customer | None:
        """Customer for a provider handle, or None when never seen."""
        identity = (
            await session.execute(
                select(CustomerIdentity).where(
                    CustomerIdentity.tenant_id == tenant_id,
                    CustomerIdentity.channel == channel,
                    CustomerIdentity.external_id == external_id,
                )
            )
        ).scalar_one_or_none()
        if identity is None:
            return None
        return (
            await session.execute(
                select(Customer).where(
                    Customer.tenant_id == tenant_id, Customer.id == identity.customer_id
                )
            )
        ).scalar_one_or_none()

    @staticmethod
    async def get_or_create_by_identity(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        channel: str,
        external_id: str,
        name: str | None = None,
        identity_extra: dict | None = None,
    ) -> Customer:
        """Find-or-create the customer + identity for a provider handle."""
        existing = await CustomerService.find_by_identity(session, tenant_id, channel, external_id)
        if existing is not None:
            return existing
        customer = Customer(
            tenant_id=tenant_id,
            name=(name or "").strip() or None,
            phone=external_id if channel == "whatsapp" else None,
        )
        session.add(customer)
        await session.flush()
        session.add(
            CustomerIdentity(
                tenant_id=tenant_id,
                customer_id=customer.id,
                channel=channel,
                external_id=external_id,
                extra=dict(identity_extra or {}),
            )
        )
        await session.flush()
        return customer

    @staticmethod
    async def channel_identity(
        session: AsyncSession, tenant_id: uuid.UUID, customer_id: uuid.UUID, channel: str
    ) -> CustomerIdentity | None:
        """The identity row for one customer on one channel."""
        return (
            await session.execute(
                select(CustomerIdentity).where(
                    CustomerIdentity.tenant_id == tenant_id,
                    CustomerIdentity.customer_id == customer_id,
                    CustomerIdentity.channel == channel,
                )
            )
        ).scalar_one_or_none()

    @staticmethod
    async def get_for_tenant(
        session: AsyncSession, tenant_id: uuid.UUID, customer_id: uuid.UUID
    ) -> Customer | None:
        """One customer by id within the tenant."""
        return (
            await session.execute(
                select(Customer).where(
                    Customer.tenant_id == tenant_id, Customer.id == customer_id
                )
            )
        ).scalar_one_or_none()
