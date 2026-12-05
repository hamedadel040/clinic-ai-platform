"""Outbound consent — local shim of the platform's ``app.core.consent``.

The copied inbox service gates marketing/broadcast sends on the
customer's consent (``service.py``). This assembly has no consent store,
so evaluation always allows and says so in its reason. A production
deployment must back this with the real consent records — otherwise
opted-out customers can be messaged.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

MARKETING_PURPOSE = "marketing"


@dataclass
class ConsentResult:
    allowed: bool
    reason: str = ""
    channel: str | None = None
    purpose: str | None = None


async def evaluate_outbound_consent(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    customer_id: uuid.UUID | None = None,
    channel: str | None = None,
    purpose: str = MARKETING_PURPOSE,
) -> ConsentResult:
    """Evaluate whether an outbound message may be sent (stub: allows)."""
    return ConsentResult(
        allowed=True,
        reason="no consent store in this assembly — treated as allowed",
        channel=channel,
        purpose=purpose,
    )
