"""PII redaction — local shim of the platform's ``app.core.field_auth``.

``redact_fields`` replaces the values of PII keys with ``"[redacted]"``
unless the caller holds ``pii:read``. The copied inbox code relies on
one subtlety (see ``routers/_deps.py``): when ``fields_to_redact`` is
given, redaction is UNCONDITIONAL for those fields — the permission
check happens in the caller (``_redact_inbox_item``), not here.
"""

from __future__ import annotations

#: Default PII keys. The inbox adds its own (``customer_phone`` etc.) at
#: the call site; see ``routers/_deps.py::_INBOX_PII_FIELDS``.
PII_FIELDS = frozenset(
    {
        "phone",
        "email",
        "name",
        "first_name",
        "last_name",
        "address",
        "customer_phone",
        "customer_handle",
        "customer_avatar_url",
    }
)

_REDACTED = "[redacted]"


def redact_fields(
    item: dict,
    *,
    permission_codes: set[str] | None = None,
    fields_to_redact: frozenset | set[str] | None = None,
) -> dict:
    """Return a copy of ``item`` with PII values redacted.

    With ``fields_to_redact`` given, those fields are redacted
    unconditionally (the caller already decided the caller may not see
    them). Otherwise the default ``PII_FIELDS`` apply only when the caller
    lacks ``pii:read``.
    """
    out = dict(item)
    if fields_to_redact is not None:
        for key in fields_to_redact:
            if key in out and out[key] is not None:
                out[key] = _REDACTED
        return out
    if permission_codes is not None and "pii:read" in permission_codes:
        return out
    for key in PII_FIELDS:
        if key in out and out[key] is not None:
            out[key] = _REDACTED
    return out
