"""Meta scopes — local shim of ``app.modules.customers.meta_scopes``.

A private reply (answering a public comment in a private Messenger
message) needs the ``pages_messaging`` permission on the Page grant.
``missing_private_reply_scopes`` reports True when the granted scope
list does not include it — the copied callers then tell the staff to
reconnect the Page instead of meeting a Meta refusal.
"""

from __future__ import annotations

#: Scopes a private reply needs on the Page grant.
PRIVATE_REPLY_SCOPES = frozenset({"pages_messaging"})


def missing_private_reply_scopes(granted_scopes) -> bool:
    """True when the granted scopes lack a scope a private reply needs."""
    if not granted_scopes:
        return True
    granted = {str(s).strip() for s in granted_scopes}
    return bool(PRIVATE_REPLY_SCOPES - granted)
