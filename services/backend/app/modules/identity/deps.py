"""Identity dependencies — staff auth for the copied inbox routers.

Real Bearer auth (the same HMAC access tokens the dashboard API uses —
see ``app.core.security`` and ``app.routers.dashboard.get_current_auth``):

* ``Authorization: Bearer <token>`` is REQUIRED on every route that
  takes a ``TenantContext``. The token carries ``sub`` (user id),
  ``tenant_id`` and ``auth_version``; the user is loaded from the DB and
  must be active with a matching ``auth_version`` (logout / password
  reset revokes every outstanding token).
* The token's ``tenant_id`` is authoritative. ``X-Tenant-Id``,
  ``X-User-Id``, ``X-Role`` and ``X-Permissions`` headers are IGNORED —
  they used to be trusted verbatim with no signature, so anyone could
  forge any tenant, role or permission (sale-readiness audit §3c).
* Permissions come from the caller's ``tenant_users`` role, never from
  the client: owner / manager get the full staff set, reception gets
  everything except ``settings:write``, platform admins get everything.

``require_permission(code)`` returns a FastAPI dependency that builds
the context and refuses the request when the code is absent from the
role's set.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal
from app.core.errors import PermissionDeniedError
from app.core.security import decode_token
from app.modules.identity.models import TenantUser, User

#: Lifecycle states allowed to use the API (stream auth, §48).
_API_LIFECYCLE_STATES = frozenset({"active", "trial", "trialing"})

#: Permissions each staff role holds. Derived server-side from the
#: ``tenant_users`` membership row — never from a client header.
_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "admin": frozenset(
        {"conversations:read", "conversations:write", "pii:read", "settings:write"}
    ),
    "owner": frozenset(
        {"conversations:read", "conversations:write", "pii:read", "settings:write"}
    ),
    "manager": frozenset(
        {"conversations:read", "conversations:write", "pii:read", "settings:write"}
    ),
    "reception": frozenset({"conversations:read", "conversations:write", "pii:read"}),
}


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


def _parse_uuid(raw: object) -> uuid.UUID | None:
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


async def authenticate_staff(
    request: Request, session: AsyncSession
) -> tuple[User, uuid.UUID, str]:
    """Verify the Bearer staff token and load the caller (DB-backed).

    Returns ``(user, tenant_id, role_code)``. Raises 401 for a missing /
    invalid / expired / revoked token and 403 when the user has no
    membership in the token's tenant. The token's tenant is
    authoritative — no client header can change it.
    """
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    try:
        payload = decode_token(auth_header[7:].strip())
    except ValueError:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    if payload.get("type") != "access":
        raise HTTPException(status_code=401, detail="invalid token type")
    user_id = _parse_uuid(payload.get("sub"))
    tenant_id = _parse_uuid(payload.get("tenant_id"))
    if user_id is None or tenant_id is None:
        raise HTTPException(status_code=401, detail="invalid token claims")
    user = (
        await session.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="user not found or inactive")
    if int(payload.get("auth_version") or 0) != int(user.auth_version or 0):
        raise HTTPException(status_code=401, detail="session revoked — sign in again")
    if user.is_admin:
        return user, tenant_id, "admin"
    membership = (
        await session.execute(
            select(TenantUser).where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=403, detail="no membership in this tenant")
    return user, tenant_id, membership.role_code or "reception"


async def _build_context(request: Request, session: AsyncSession) -> TenantContext:
    user, tenant_id, role_code = await authenticate_staff(request, session)
    return TenantContext(
        session=session,
        tenant_id=tenant_id,
        user=user,
        role_code=role_code,
        permission_codes=set(_ROLE_PERMISSIONS.get(role_code, frozenset())),
    )


async def get_tenant_context(
    request: Request, session: AsyncSession = Depends(get_db_session)
) -> TenantContext:
    """Build the tenant context from the verified Bearer token (no permission check)."""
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
