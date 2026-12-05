"""Circuit breaker — local shim of the platform's ``app.core.circuit_breaker``.

The copied gateways wrap every provider call in
``get_breaker(PROVIDER_X).call(fn)``. This assembly's breaker is always
closed: ``call`` just awaits the function. A production deployment must
restore real breaker state (open/half-open, failure counts) so a dead
provider fails fast instead of timing out every send.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

PROVIDER_WHATSAPP = "whatsapp"
PROVIDER_MESSENGER = "messenger"
PROVIDER_INSTAGRAM = "instagram"
PROVIDER_TELEGRAM = "telegram"
PROVIDER_EMAIL = "email"


class CircuitBreaker:
    """Always-closed breaker (see module docstring)."""

    def __init__(self, provider: str):
        self.provider = provider

    async def call(self, fn: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        return await fn(*args, **kwargs)


_breakers: dict[str, CircuitBreaker] = {}


def get_breaker(provider: str) -> CircuitBreaker:
    """Return the (always closed) breaker for ``provider``."""
    if provider not in _breakers:
        _breakers[provider] = CircuitBreaker(provider)
    return _breakers[provider]
