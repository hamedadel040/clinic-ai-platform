"""Tenancy helpers — local shim of the platform's ``app.core.tenancy``.

The clinic agent resolves its tenant's currency from the clinic's own
``Clinic`` row (``app/modules/ai/agents/clinic/models.py``), so this
module only carries the small shared helpers the assembly needs.
"""

from __future__ import annotations

import uuid

from app.core.db import current_tenant_id


def tenant_id_or_default(raw: str | uuid.UUID | None) -> uuid.UUID:
    """Parse a tenant id, falling back to the task-bound or default tenant."""
    from app.core.config import get_settings

    if raw:
        return uuid.UUID(str(raw))
    bound = current_tenant_id()
    if bound:
        return uuid.UUID(bound)
    return uuid.UUID(get_settings().default_tenant_id)
