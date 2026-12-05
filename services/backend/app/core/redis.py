"""Redis — local shim of the platform's ``app.core.redis``.

No Redis is bundled in this assembly, so ``get_redis_or_none`` always
returns ``None``. Every caller in the copied code treats ``None`` as
"degraded but working" (rate-limit checks are skipped, Meta enforces the
same limits server-side). A production deployment should set ``REDIS_URL``
and return a real client here.
"""

from __future__ import annotations


def get_redis_or_none():
    """Return a Redis client, or ``None`` when none is configured (always, here)."""
    return None
