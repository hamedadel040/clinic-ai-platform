"""Outbound marketing consent — real store (audit review-2 item 7a).

Replaces the stub that always allowed: marketing / promotional sends
are now checked against durable consent records, and an opted-out
customer receives no marketing message.

Rules
-----
* Consent is per ``(customer, channel, purpose)`` and **append-only**:
  every opt-in / opt-out is a new row; the latest row decides. Nothing
  is ever updated in place, so the history of what a customer agreed
  to (and when, and where the record came from) is preserved.
* ``channel=None`` on a record means "every channel" — a global
  opt-out (e.g. the patient said "stop" without naming a channel)
  beats a channel-specific opt-in. A channel-specific record beats a
  global record only when it is newer.
* **Marketing requires an explicit opt-in.** No record on file means
  the send is refused — the old stub's "no store, treated as allowed"
  is exactly the gap this closes. A customer who never opted in is
  never marketed to.
* **Transactional is separate and unaffected.** Booking
  confirmations, reminders, no-show follow-ups and replies inside an
  open conversation go through ``ConversationService.add_message``,
  which never calls this gate — it cannot express a marketing purpose
  by construction (see the §32 comment there). Only the promotional
  door (``add_promotional_message`` / automation sends) runs this
  check. Opting out of marketing never blocks a booking confirmation.
* An opt-out is honored immediately: the check reads the latest row
  at send time, with no cache in between.

Recording consent is a staff action (dashboard
``POST /api/conversations/{id}/consent``) or an import; the ``source``
says where the record came from (``dashboard``, ``whatsapp_stop``,
``import``, ...).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import String, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import AppendOnlyCreatedAtMixin, TenantMixin

MARKETING_PURPOSE = "marketing"

#: Consent states stored on a record.
OPT_IN = "opt_in"
OPT_OUT = "opt_out"
CONSENT_STATUSES = (OPT_IN, OPT_OUT)


class ConsentRecord(TenantMixin, AppendOnlyCreatedAtMixin, Base):
    """One append-only marketing-consent event for one customer.

    The latest row per ``(tenant, customer, channel, purpose)`` is the
    customer's current consent. ``channel`` NULL = every channel.
    """

    __tablename__ = "consent_records"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    channel: Mapped[str | None] = mapped_column(String(31), nullable=True)
    purpose: Mapped[str] = mapped_column(String(63), nullable=False, default=MARKETING_PURPOSE)
    status: Mapped[str] = mapped_column(String(15), nullable=False)
    #: Where the record came from: ``dashboard`` (staff), ``whatsapp_stop``,
    #: ``import``, ... — never a secret, just provenance.
    source: Mapped[str | None] = mapped_column(String(63), nullable=True)


@dataclass
class ConsentResult:
    allowed: bool
    reason: str = ""
    channel: str | None = None
    purpose: str | None = None
    #: The consent state that decided the check: ``opt_in`` | ``opt_out``
    #: | ``none`` (no record on file).
    status: str = "none"


async def record_consent(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    customer_id: uuid.UUID,
    status: str,
    channel: str | None = None,
    purpose: str = MARKETING_PURPOSE,
    source: str,
) -> ConsentRecord:
    """Append one consent event (opt-in or opt-out) for a customer.

    ``channel=None`` records a global decision for every channel.
    Never updates an existing row — the new row becomes the latest.
    """
    if status not in CONSENT_STATUSES:
        raise ValueError(f"unknown consent status: {status!r}")
    row = ConsentRecord(
        tenant_id=tenant_id,
        customer_id=customer_id,
        channel=channel,
        purpose=purpose,
        status=status,
        source=source,
    )
    session.add(row)
    await session.flush()
    return row


async def latest_consent(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    customer_id: uuid.UUID,
    channel: str | None = None,
    purpose: str = MARKETING_PURPOSE,
) -> ConsentRecord | None:
    """The latest consent record for (customer, channel, purpose).

    A global record (``channel`` NULL) applies to every channel; when
    both a global and a channel-specific record exist, the newer one
    wins. ``channel=None`` on the query means "any channel".
    """
    stmt = select(ConsentRecord).where(
        ConsentRecord.tenant_id == tenant_id,
        ConsentRecord.customer_id == customer_id,
        ConsentRecord.purpose == purpose,
    )
    if channel is not None:
        stmt = stmt.where(
            (ConsentRecord.channel == channel) | (ConsentRecord.channel.is_(None))
        )
    stmt = stmt.order_by(
        ConsentRecord.created_at.desc(), ConsentRecord.id.desc()
    ).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_marketing_consent(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    customer_id: uuid.UUID,
    channel: str | None = None,
    purpose: str = MARKETING_PURPOSE,
) -> dict | None:
    """The customer's current marketing consent, for the dashboard/API.

    ``None`` when no record is on file. The dict is JSON-safe.
    """
    row = await latest_consent(
        session, tenant_id, customer_id=customer_id, channel=channel, purpose=purpose
    )
    if row is None:
        return None
    created = row.created_at
    if created is not None and created.tzinfo is None:
        from datetime import UTC

        created = created.replace(tzinfo=UTC)
    return {
        "status": row.status,
        "channel": row.channel,
        "purpose": row.purpose,
        "source": row.source,
        "updated_at": created.isoformat() if created else None,
    }


async def evaluate_outbound_consent(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    customer_id: uuid.UUID | None = None,
    channel: str | None = None,
    purpose: str = MARKETING_PURPOSE,
) -> ConsentResult:
    """Evaluate whether an outbound marketing message may be sent.

    Allowed only on an explicit, still-current opt-in. No record, an
    opt-out, or no identifiable customer all refuse — marketing is
    opt-in, never assumed.
    """
    if customer_id is None:
        return ConsentResult(
            allowed=False,
            reason="no customer — marketing consent cannot be verified",
            channel=channel,
            purpose=purpose,
            status="none",
        )
    row = await latest_consent(
        session, tenant_id, customer_id=customer_id, channel=channel, purpose=purpose
    )
    if row is None:
        return ConsentResult(
            allowed=False,
            reason="no marketing consent on file — marketing requires an explicit opt-in",
            channel=channel,
            purpose=purpose,
            status="none",
        )
    if row.status == OPT_OUT:
        scope = f" on {row.channel}" if row.channel else ""
        return ConsentResult(
            allowed=False,
            reason=(
                f"customer opted out of {purpose}{scope}"
                + (f" at {row.created_at.isoformat()}" if row.created_at else "")
                + (f" (source: {row.source})" if row.source else "")
            ),
            channel=channel,
            purpose=purpose,
            status=OPT_OUT,
        )
    return ConsentResult(
        allowed=True,
        reason=(
            f"customer opted in to {purpose}"
            + (f" on {row.channel}" if row.channel else "")
            + (f" (source: {row.source})" if row.source else "")
        ),
        channel=channel,
        purpose=purpose,
        status=OPT_IN,
    )
