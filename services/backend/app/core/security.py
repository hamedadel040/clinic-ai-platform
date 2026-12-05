"""Tokens — local shim of the platform's ``app.core.security``.

HMAC-SHA256 signed, base64url tokens (stdlib only — no JWT library in
this assembly). Two token kinds, matching what the copied inbox code
uses:

* **access tokens** (``decode_token``): staff sessions for the SSE inbox
  stream. Payload: ``{"type": "access", "sub": user_id, "tenant_id": ...,
  "role": ..., "auth_version": ...}``.
* **visitor tokens** (``create_visitor_token`` / ``decode_visitor_token``):
  webchat widget sessions. Payload: ``{"type": "visitor", "sub":
  session_key, "tenant_id": ..., "widget": public_key}``.

``create_access_token`` is the dev helper for minting a staff token
(``POST /auth/dev-token`` when ``DEV_MODE=true``). Production must use
the platform's real JWT issuer — these tokens are only verifiable by
this service.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

from app.core.config import get_settings


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64decode(raw: str) -> bytes:
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


def _sign(payload: dict) -> str:
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    secret = get_settings().auth_secret.encode()
    sig = hmac.new(secret, body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64encode(sig)}"


def _verify(token: str) -> dict:
    try:
        body, sig = token.split(".", 1)
        secret = get_settings().auth_secret.encode()
        expected = hmac.new(secret, body.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64decode(sig), expected):
            raise ValueError("bad signature")
        payload = json.loads(_b64decode(body))
    except Exception as exc:
        raise ValueError("invalid token") from exc
    exp = payload.get("exp")
    if exp is not None and time.time() > float(exp):
        raise ValueError("token expired")
    return payload


def create_access_token(
    user_id: uuid.UUID | str,
    tenant_id: uuid.UUID | str,
    *,
    role: str | None = None,
    auth_version: int = 0,
    expires_in: int = 3600,
) -> str:
    """Mint a staff access token (dev helper; see module docstring)."""
    now = datetime.now(UTC)
    return _sign(
        {
            "type": "access",
            "sub": str(user_id),
            "tenant_id": str(tenant_id),
            "role": role,
            "auth_version": auth_version,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=expires_in)).timestamp()),
        }
    )


def decode_token(token: str) -> dict:
    """Verify an access token and return its payload."""
    return _verify(token)


def create_visitor_token(
    session_key: str, tenant_id: str, *, widget: str | None = None, expires_in: int = 30 * 24 * 3600
) -> str:
    """Mint a webchat visitor token for one widget session."""
    now = datetime.now(UTC)
    return _sign(
        {
            "type": "visitor",
            "sub": session_key,
            "tenant_id": str(tenant_id),
            "widget": widget,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=expires_in)).timestamp()),
        }
    )


def decode_visitor_token(token: str) -> dict:
    """Verify a webchat visitor token and return its claims."""
    payload = _verify(token)
    if payload.get("type") != "visitor":
        raise ValueError("not a visitor token")
    return payload
