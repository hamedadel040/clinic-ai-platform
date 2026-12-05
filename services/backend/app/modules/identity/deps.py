"""Identity dependencies — local shim of ``app.modules.identity.deps``.

DEV AUTH (read this before deploying): the platform resolves a caller
from a signed JWT and checks real permissions. This assembly has no
login flow, so ``TenantContext`` is built from request headers:

* ``X-Tenant-Id`` — tenant (else ``settings.default_tenant_id``)
* ``X-User-Id`` — staff user id (else a fixed dev user id)
* ``X-Role`` — role code (else ``owner``)
* ``X-Permissions`` — comma-separated permission codes (else a dev set
  that includes ``conversations:read``, ``conversations:write`` and
  ``pii:read``)

``require_permission(code)`` returns a FastAPI dependency that builds
the context and refuses the request when the code is absent. Nothing
here verifies a signature — do NOT expose this service publicly as-is.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import PermissionDeniedError
from app.modules.identity.models import User

DEV_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_DEV_PERMISSIONS = frozenset({"conversations:read", "conversations:write", "pii:read"})

#: Lifecycle states allowed to use the API (stream auth, §48).
_API_LIFECYCLE_STATES = frozenset({"active", "trial", "trialing"})


@dataclass
class AuthedUser:
    """An authenticated staff user (SSE stream auth)."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    role_code: str | None = None


@dataclass
class TenantContext:
    """Request-scoped tenant + user, as the copied routers expect it."""

    session: AsyncSession
    tenant_id: uuid.UUID
    user: User
    role_code: str | None = None
    permission_codes: set[str] = field(default_factory=set)


async def get_db_session():
    """Yield one request-scoped async session."""
    async with SessionLocal() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db_session)]


def _parse_uuid(raw: str | None, fallback: uuid.UUID) -> uuid.UUID:
    if not raw:
        return fallback
    try:
        return uuid.UUID(raw)
    except ValueError:
        return fallback


async def _build_context(request: Request, session: AsyncSession) -> TenantContext:
    tenant_id = _parse_uuid(
        request.headers.get("x-tenant-id"), uuid.UUID(get_settings().default_tenant_id)
    )
    user_id = _parse_uuid(request.headers.get("x-user-id"), DEV_USER_ID)
    role_code = request.headers.get("x-role") or "owner"
    raw_permissions = request.headers.get("x-permissions")
    if raw_permissions:
        permission_codes = {p.strip() for p in raw_permissions.split(",") if p.strip()}
    else:
        permission_codes = set(_DEV_PERMISSIONS)
    user = User(id=user_id, is_active=True, auth_version=0)
    return TenantContext(
        session=session,
        tenant_id=tenant_id,
        user=user,
        role_code=role_code,
        permission_codes=permission_codes,
    )


async def get_tenant_context(
    request: Request, session: AsyncSession = Depends(get_db_session)
) -> TenantContext:
    """Build the tenant context from dev headers (no permission check)."""
    return await _build_context(request, session)


TenantCtxDep = Annotated[TenantContext, Depends(get_tenant_context)]


def require_permission(code: str):
    """Return a dependency that builds the context and enforces ``code``."""

    async def _dependency(
        request: Request, session: AsyncSession = Depends(get_db_session)
    ) -> TenantContext:
        ctx = await _build_context(request, session)
        if code not in ctx.permission_codes:
            raise PermissionDeniedError(f"missing permission: {code}")
        return ctx

    return _dependency


def tenant_may_use_api(lifecycle_state: str | None) -> bool:
    """True when a tenant lifecycle state may use the API (stream auth)."""
    return lifecycle_state in _API_LIFECYCLE_STATES
