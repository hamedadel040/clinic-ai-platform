"""Operator alerts — local shim of the platform's ``app.core.ops_alerts``.

STUB: ``fire_and_forget`` logs the alert. The platform's version pages
the operator (dead-lettered webhooks, stuck syncs); this assembly has
no alerting channel wired yet.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def fire_and_forget(title: str, provider: str | None = None, *, detail: str | None = None) -> None:
    """Log an operator alert (no paging channel in this assembly)."""
    logger.warning("ops_alert title=%s provider=%s detail=%s", title, provider, detail)
