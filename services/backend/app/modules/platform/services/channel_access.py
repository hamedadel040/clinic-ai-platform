"""Channel access — local shim of ``app.modules.platform.services.channel_access``.

* ``channel_credentials_config`` reads the tenant's ``Integration`` row
  for the channel (``provider`` + ``kind="channel"``, active first) and
  returns its merged ``credentials`` + ``config`` dict — that is where
  real WhatsApp/Meta tokens live in this assembly (seeded in the DB,
  never in code). ``None`` when the channel is not connected.
* ``allowed_providers`` / ``sendable_providers`` return ``None``
  (unrestricted) — the platform's per-member channel grants do not exist
  here yet, so the inbox routes' ``_ensure_channel_access`` /
  ``_ensure_channel_send`` checks pass through. Restrict before giving
  staff with different channel grants access.
"""

from __future__ import annotations

import uuid

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.platform.models import Integration


async def channel_credentials_config(
    session: AsyncSession, tenant_id: uuid.UUID, channel: str
) -> dict | None:
    """Merged credentials+config for one connected channel, or None."""
    row = (
        await session.execute(
            select(Integration)
            .where(
                Integration.tenant_id == tenant_id,
                Integration.provider == channel,
                Integration.kind == "channel",
            )
            .order_by(
                case((Integration.status.in_(("active", "connected")), 0), else_=1),
                Integration.id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    merged: dict = {}
    merged.update(row.credentials or {})
    merged.update(row.config or {})
    merged.setdefault("provider", row.provider)
    merged.setdefault("status", row.status)
    return merged


async def allowed_providers(
    session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, role_code: str | None
) -> set[str] | None:
    """Channels the user may SEE — None means unrestricted (see docstring)."""
    return None


async def sendable_providers(
    session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, role_code: str | None
) -> set[str] | None:
    """Channels the user may SEND on — None means unrestricted (see docstring)."""
    return None
