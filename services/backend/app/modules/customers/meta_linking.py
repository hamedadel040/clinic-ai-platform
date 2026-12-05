"""Meta backfill bounds — local shim of ``app.modules.customers.meta_linking``.

The Messenger reconcile walk is bounded by how much recent history the
provider can list. The platform's bounds come from provider docs; this
assembly keeps the same shape (a small dataclass with ``max_items`` /
``max_pages``) and conservative defaults. Only Messenger backfill is
supported here.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BackfillBounds:
    max_items: int
    max_pages: int


def backfill_supported(provider: str) -> tuple[bool, str | None]:
    """Whether a backfill walk is supported for ``provider``."""
    if provider == "messenger":
        return True, None
    return False, f"backfill not supported for provider: {provider}"


def backfill_bounds(provider: str) -> BackfillBounds:
    """How much recent history a backfill walk may read for ``provider``."""
    if provider == "messenger":
        return BackfillBounds(max_items=100, max_pages=10)
    raise ValueError(f"backfill not supported for provider: {provider}")
