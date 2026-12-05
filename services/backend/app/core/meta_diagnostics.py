"""Channel diagnostics — local shim of the platform's ``app.core.meta_diagnostics``.

STUB: records channel issues to the log only. The platform's version
persists them for the channel-health screen; this assembly has no such
screen yet.
"""

from __future__ import annotations

import logging
import uuid

logger = logging.getLogger(__name__)


async def record_channel_issue(
    kind: str,
    *,
    channel: str | None = None,
    tenant_id: uuid.UUID | None = None,
    details: dict | None = None,
) -> None:
    """Log a channel issue (no durable record in this assembly)."""
    logger.warning(
        "channel_issue kind=%s channel=%s tenant=%s details=%s",
        kind,
        channel,
        tenant_id,
        details or {},
    )
