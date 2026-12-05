"""Log redaction — local shim of the platform's ``app.core.log_redaction``.

Masks credential-shaped values (``api_key=...``, ``token: ...``,
``Bearer ...``) before they reach logs. It is a safety net, not a
guarantee: never log secrets in the first place.
"""

from __future__ import annotations

import re

_PATTERNS = [
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|secret|password|authorization)\s*[:=]\s*\S+"),
    re.compile(r"(?i)Bearer\s+\S+"),
]


def redact(text: str) -> str:
    """Mask credential-looking fragments in ``text``."""
    out = text
    for pattern in _PATTERNS:
        out = pattern.sub(lambda m: m.group(0).split(":", 1)[0].split("=", 1)[0] + "=[redacted]" if ":" in m.group(0) or "=" in m.group(0) else "[redacted]", out)
    return out
