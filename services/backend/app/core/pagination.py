"""Keyset pagination — local shim of the platform's ``app.core.pagination``.

Cursor = urlsafe base64 of ``[created_at_iso, id]`` — the row's own sort
key, matching how the copied inbox routers use it (``decode_cursor`` →
``(before_created_at, before_id)``). A malformed cursor raises
``InvalidCursorError`` instead of silently restarting the list.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import datetime

from app.core.errors import InvalidCursorError


def encode_cursor(created_at: datetime | None, row_id: uuid.UUID | str) -> str:
    """Encode one keyset position."""
    payload = [
        created_at.isoformat() if created_at is not None else None,
        str(row_id),
    ]
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime | None, uuid.UUID | None]:
    """Decode a keyset cursor back to ``(created_at, id)``."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode())
        created_at_raw, row_id_raw = json.loads(raw)
        created_at = datetime.fromisoformat(created_at_raw) if created_at_raw else None
        row_id = uuid.UUID(row_id_raw) if row_id_raw else None
        return created_at, row_id
    except (ValueError, TypeError, binascii.Error, KeyError) as exc:
        raise InvalidCursorError("invalid pagination cursor") from exc
