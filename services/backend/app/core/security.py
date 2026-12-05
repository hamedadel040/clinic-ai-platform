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


# ---------------------------------------------------------------- passwords
# stdlib only (hashlib.pbkdf2_hmac, no new dependency): the dashboard auth
# flow stores ``pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>`` in
# ``users.password_hash``. Passwords are never logged or returned.

_PBKDF2_ITERATIONS = 200_000


def hash_password(password: str) -> str:
    """Hash a password for storage (PBKDF2-HMAC-SHA256, random 16-byte salt)."""
    import os
    import secrets as _secrets  # local import: name clash with module-level none

    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS
    )
    return (
        f"pbkdf2_sha256${_PBKDF2_ITERATIONS}"
        f"${_b64encode(salt)}${_b64encode(digest)}"
    )


def verify_password(password: str, password_hash: str | None) -> bool:
    """Constant-time check of a password against a stored hash."""
    if not password_hash:
        return False
    try:
        _algo, iterations, salt_b64, hash_b64 = password_hash.split("$", 3)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            _b64decode(salt_b64),
            int(iterations),
        )
        return hmac.compare_digest(digest, _b64decode(hash_b64))
    except Exception:
        return False


def hash_reset_token(token: str) -> str:
    """Store only the SHA-256 of a one-time token, never the token itself.

    Shared by the password-reset token and the staff-invitation token —
    both are single-use secrets whose hash is what the database holds.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_password_reset_token() -> str:
    """A one-time reset token (sent to the user; only its hash is stored)."""
    import secrets

    return secrets.token_urlsafe(32)


def create_invitation_token() -> str:
    """A one-time invitation token (same shape as a reset token)."""
    import secrets

    return secrets.token_urlsafe(32)
