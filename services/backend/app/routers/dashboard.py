"""Dashboard REST API (``/api``) — the Base44-free surface for the clinic dashboard.

Replaces every ``src/lib/server/*.js`` server function the dashboard used
to call through Base44 entities (see ``API-CONTRACT.md`` for the full
contract and the operation-by-operation mapping).

Auth
----
Real session auth, stdlib only (no JWT library — see ``app.core.security``):
``POST /api/auth/register|login`` mints an HMAC-signed access token
(``Authorization: Bearer <token>``, 12h); the token carries
``sub`` (user id), ``tenant_id`` and ``auth_version``. Every request loads
the user from the DB and checks ``is_active`` + ``auth_version`` (bumped
by logout / password reset, which invalidates all outstanding tokens).
The tenant in the token is authoritative — ``X-Tenant-Id`` headers are
ignored here, so a caller cannot pick another tenant.

Tenancy (audit P0-1)
--------------------
Every resource is scoped to the caller's tenant: ``Clinic`` is the
singleton row for that tenant, and every Appointment / Patient /
Conversation / Message / Job / WaitlistEntry / LlmUsage read or write
filters on ``tenant_id`` AND (where the row has one) ``clinic_id``.
Platform admins (``users.is_admin``) may pass an explicit ``clinic_id``
(or ``tenant_id``) to act on another clinic; everyone else gets 403
when the row is not theirs. There is no Staff table: staff membership is
``tenant_users`` (role ``owner`` | ``manager`` | ``reception``), and the
dashboard's ``Staff`` rows are that join rendered with the clinic id.

WhatsApp token (audit P0-6)
---------------------------
No endpoint accepts or returns a WhatsApp access token. The clinic's
``whatsapp_phone_number_id`` / ``whatsapp_display`` are routing data and
are returned; the token lives in the channel ``Integration``
credentials / env secrets and is never read here.

Jobs (audit P0-3)
----------------
``POST /api/jobs/run`` is the external-cron entry point, protected by
the shared secret ``JOBS_RUN_SECRET`` (``x-jobs-secret`` header,
constant-time compare; 503 when unset, 401 on a wrong secret).
``POST /api/jobs/run-now`` is the same runner for a signed-in staff
member, scoped to their own clinic. The runner mirrors the dashboard's
``jobs.server.js`` retry policy (3 attempts, backoff 5m → 30m → 2h;
unknown kinds are cancelled as ``module_disabled``). Sending a reminder
queues the outbound template message through
``ConversationService.add_message`` — exactly like a staff reply — so
delivery still depends on the outbox worker (see API-CONTRACT.md §Jobs).
"""

from __future__ import annotations

import hmac
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import anyio
from app.core.mailer import send_password_reset_email

from app.core.audit import AuditLog
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.security import (
    create_invitation_token,
    create_access_token,
    create_password_reset_token,
    decode_token,
    hash_password,
    hash_reset_token,
    verify_password,
)
from app.modules.ai.agents.clinic.models import (
    AgentTrace,
    Appointment,
    Clinic,
    ClinicAgentJob,
    ClinicKnowledgeItem,
    ClinicLlmKey,
    ClinicService,
    Doctor,
    LlmUsage,
    Patient,
    WaitlistEntry,
)
from app.modules.ai.agents.clinic.trace import mask_phone
from app.modules.ai.agents.clinic.models import record_sync_deletion
from app.modules.conversations.models import Conversation, Message
from app.modules.conversations.policy import OutboundBlockedError
from app.modules.conversations.service import ConversationService
from app.modules.conversations.worker import run_worker_cycle
from app.modules.customers.models import Customer
from app.modules.customers.service import CustomerService
from app.modules.identity.models import StaffInvitation, Tenant, TenantUser, User
from app.modules.platform.models import WebhookEvent

router = APIRouter(prefix="/api", tags=["dashboard"])

APPOINTMENT_STATUSES = ("requested", "confirmed", "cancelled", "completed", "no_show")
STAFF_ROLES = ("manager", "reception")
KNOWN_MODULES = (
    "booking_link", "live_booking", "self_service", "reminders", "waitlist",
    "recall", "multi_doctor", "treatment_plans", "reviews", "reports",
    "full_dashboard", "instagram_channel",
)
JOB_RETRY_DELAYS_MIN = (5, 30, 120)
MAX_JOB_ATTEMPTS = 3
# P1-5: a job claim is a lease. A runner that dies after claiming leaves
# the job "running"; after this many minutes another run may reclaim it.
# Attempts were already bumped by the claim, so a repeatedly-crashing job
# still ends "failed" after MAX_JOB_ATTEMPTS instead of retrying forever.
JOB_CLAIM_LEASE_MIN = 10
SESSION_TTL_SECONDS = 12 * 3600


# ------------------------------------------------------------------ helpers

async def _get_session():
    async with SessionLocal() as session:
        yield session


def _s(value):
    """JSON-safe scalar (UUID / datetime / Decimal → str).

    Storage stays UTC; SQLite returns naive datetimes, so a naive value
    is read as UTC (the same rule as ``as_utc_aware``) — otherwise the
    same row serializes with ``+00:00`` when freshly written and without
    it when re-read, and the dashboard cannot compare times.
    """
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _parse_uuid(raw: str | None) -> uuid.UUID | None:
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _parse_since(raw: str | None) -> datetime | None:
    """Parse a delta-sync ``since`` watermark (ISO-8601) to a UTC instant.

    A naive value is read as UTC (the same rule as ``_s`` for storage).
    ``None`` means "no watermark — full pull". An unparseable value is a
    422, not a silent full pull: a client that meant to resume would
    otherwise re-download everything and, worse, believe it was caught
    up. ``since`` is INCLUSIVE (``updated_at >= since``): rows sharing
    the watermark timestamp are re-delivered, and the client upserts by
    id, so resuming a truncated page can never skip a row.
    """
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="since must be an ISO-8601 timestamp") from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _today_str(timezone: str | None) -> str:
    try:
        tz = ZoneInfo(timezone) if timezone else ZoneInfo("Asia/Riyadh")
    except Exception:
        tz = ZoneInfo("Asia/Riyadh")
    return datetime.now(tz).date().isoformat()


def _clinic_day_range(date_str: str, timezone: str | None = None) -> tuple[datetime, datetime]:
    """UTC range for one clinic-local calendar day."""
    try:
        tz = ZoneInfo(timezone) if timezone else ZoneInfo("Asia/Riyadh")
    except Exception:
        tz = ZoneInfo("Asia/Riyadh")
    day = datetime.fromisoformat(date_str).date()
    start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)
    return start, start + timedelta(days=1)


def _as_utc(value: datetime | None, timezone: str | None) -> datetime | None:
    """A datetime as a UTC instant for storage. A naive value is read as
    clinic-local (the agent's ``_parse_starts_at`` rule); an aware one is
    converted. Storage stays UTC on every dialect — SQLite drops the
    offset on write, so storing a local-aware value would come back as
    a naive LOCAL wall time and every later comparison would be off by
    the clinic's offset."""
    if value is None:
        return None
    if value.tzinfo is None:
        try:
            tz = ZoneInfo(timezone) if timezone else ZoneInfo("Asia/Riyadh")
        except Exception:
            tz = ZoneInfo("Asia/Riyadh")
        value = value.replace(tzinfo=tz)
    return value.astimezone(UTC)


@dataclass
class DashboardAuth:
    user: User
    tenant_id: uuid.UUID
    role_code: str  # "admin" | "owner" | "manager" | "reception"
    clinic: Clinic | None = None

    @property
    def is_admin(self) -> bool:
        return self.role_code == "admin"

    @property
    def can_manage(self) -> bool:
        """Dashboard canManage: platform admin or clinic manager/owner."""
        return self.role_code in ("admin", "owner", "manager")


async def _load_clinic(session: AsyncSession, tenant_id: uuid.UUID) -> Clinic | None:
    return (
        await session.execute(
            select(Clinic).where(Clinic.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()


async def get_current_auth(
    request: Request, session: AsyncSession = Depends(_get_session)
) -> DashboardAuth:
    """Verify the Bearer session token and load the caller (DB-backed)."""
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
        role_code = "admin"
    else:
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
        role_code = membership.role_code or "reception"
    clinic = await _load_clinic(session, tenant_id)
    return DashboardAuth(user=user, tenant_id=tenant_id, role_code=role_code, clinic=clinic)


Auth = Depends(get_current_auth)


def _require_manage(auth: DashboardAuth) -> None:
    if not auth.can_manage:
        raise HTTPException(status_code=403, detail="manager or admin only")


def _require_admin(auth: DashboardAuth) -> None:
    if not auth.is_admin:
        raise HTTPException(status_code=403, detail="platform admin only")

def _require_owner_or_admin(auth: DashboardAuth) -> None:
    """Staff management: the clinic OWNER runs their own team, not just
    the platform admin. Managers and reception staff may not."""
    if not auth.is_admin and auth.role_code != "owner":
        raise HTTPException(status_code=403, detail="clinic owner or platform admin only")


def _guard_staff_target(auth: DashboardAuth, row: TenantUser) -> None:
    """An owner may manage their own staff — but never another owner
    and never themselves (demoting or removing an owner, or removing
    their own membership, would lock the clinic out). A platform admin
    is not bound by this (they own no clinic of their own)."""
    if auth.is_admin:
        return
    if row.user_id == auth.user.id:
        raise HTTPException(status_code=403, detail="you cannot change your own membership")
    if (row.role_code or "") == "owner":
        raise HTTPException(status_code=403, detail="only a platform admin can change an owner's membership")



async def _resolve_clinic(
    session: AsyncSession, auth: DashboardAuth, clinic_id: str | None = None
) -> Clinic:
    """The clinic this caller may touch (P0-1: never another tenant's).

    ``clinic_id`` is honoured only for platform admins; anyone else must
    ask for their own clinic (or omit it) or gets 403.
    """
    if clinic_id:
        wanted = _parse_uuid(clinic_id)
        if wanted is None:
            raise HTTPException(status_code=404, detail="clinic not found")
        clinic = (
            await session.execute(select(Clinic).where(Clinic.id == wanted))
        ).scalar_one_or_none()
        if clinic is None:
            raise HTTPException(status_code=404, detail="clinic not found")
        if not auth.is_admin and clinic.tenant_id != auth.tenant_id:
            raise HTTPException(status_code=403, detail="not your clinic")
        return clinic
    if auth.clinic is not None:
        return auth.clinic
    if auth.is_admin:
        raise HTTPException(
            status_code=400, detail="admin must pass clinic_id"
        )
    raise HTTPException(
        status_code=404, detail="no clinic configured for this tenant"
    )


async def _audit(
    session: AsyncSession, auth: DashboardAuth, *, action: str, resource_type: str,
    resource_id: str, details: str | None = None,
) -> None:
    session.add(
        AuditLog(
            tenant_id=auth.tenant_id,
            actor_user_id=auth.user.id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
        )
    )


async def _faq_items(session: AsyncSession, clinic: Clinic) -> list[dict]:
    rows = (
        await session.execute(
            select(ClinicKnowledgeItem)
            .where(
                ClinicKnowledgeItem.tenant_id == clinic.tenant_id,
                ClinicKnowledgeItem.clinic_id == clinic.id,
                ClinicKnowledgeItem.source_type == "faq",
            )
            .order_by(ClinicKnowledgeItem.created_at)
        )
    ).scalars().all()
    return [{"q": r.title, "a": r.content} for r in rows]


async def _services_of(session: AsyncSession, clinic: Clinic, since: datetime | None = None) -> list[dict]:
    stmt = (
        select(ClinicService)
        .where(
            ClinicService.tenant_id == clinic.tenant_id,
            ClinicService.clinic_id == clinic.id,
        )
        .order_by(ClinicService.created_at)
    )
    if since is not None:
        stmt = stmt.where(ClinicService.updated_at >= since)
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(r.id), "name": r.name, "description": r.description,
            "price": _s(r.price), "duration_minutes": r.duration_minutes,
            "prep_instructions": r.prep_instructions, "aftercare": r.aftercare,
            "doctor_ids": r.doctor_ids or [], "is_active": r.is_active,
        }
        for r in rows
    ]


async def _doctors_of(session: AsyncSession, clinic: Clinic, since: datetime | None = None) -> list[dict]:
    stmt = (
        select(Doctor)
        .where(
            Doctor.tenant_id == clinic.tenant_id,
            Doctor.clinic_id == clinic.id,
        )
        .order_by(Doctor.created_at)
    )
    if since is not None:
        stmt = stmt.where(Doctor.updated_at >= since)
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(r.id), "name": r.name, "title": r.title,
            "specialty": r.specialty, "working_hours": r.working_hours or [],
            "days_off": r.days_off or [], "is_active": r.is_active,
        }
        for r in rows
    ]


async def clinic_public(session: AsyncSession, clinic: Clinic) -> dict:
    """The dashboard's public clinic shape — never a WhatsApp token."""
    return {
        "id": str(clinic.id), "name": clinic.name, "specialty": clinic.specialty,
        "timezone": clinic.timezone, "currency": clinic.currency,
        "country": clinic.country,
        "dialect": clinic.dialect, "response_language": clinic.response_language,
        "greeting": clinic.greeting, "agent_persona": clinic.persona_prompt,
        "show_prices": clinic.show_prices, "handoff_enabled": clinic.handoff_enabled,
        "deposit_policy": clinic.deposit_policy,
        "working_hours": clinic.working_hours or [],
        "branches": clinic.branches or [], "insurance": clinic.insurance or [],
        "payment_methods": clinic.payment_methods or [],
        "policies": clinic.policies or {}, "status": clinic.status,
        "whatsapp_phone_number_id": clinic.whatsapp_phone_number_id,
        "whatsapp_display": clinic.whatsapp_display,
        "booking_link_url": clinic.booking_link_url,
        "review_link": clinic.review_link,
        "retention_days": clinic.retention_days,
        "group_name": clinic.group_name, "size": clinic.size,
        "plan": clinic.plan, "slug": clinic.slug,
        "modules": clinic.modules or [],
        "module_settings": clinic.module_settings or {},
        "limits": clinic.limits or {},
        "sheet_id": clinic.sheet_id, "storage_adapter": clinic.storage_adapter,
        "services": await _services_of(session, clinic),
        "doctors": await _doctors_of(session, clinic),
        "faq": await _faq_items(session, clinic),
        "created_at": _s(clinic.created_at), "updated_at": _s(clinic.updated_at),
    }


def _appointment_out(a: Appointment) -> dict:
    return {
        "id": str(a.id), "clinic_id": str(a.clinic_id),
        "patient_phone": a.patient_phone, "patient_name": a.patient_name,
        "doctor_id": _s(a.doctor_id), "doctor_name": a.doctor_name,
        "service_id": _s(a.service_id), "service_name": a.service_name,
        "price": _s(a.price), "starts_at": _s(a.starts_at), "ends_at": _s(a.ends_at),
        "status": a.status, "source": a.source, "notes": a.notes,
        "conversation_id": _s(a.conversation_id),
        "preferred_time": a.preferred_time,
        "created_at": _s(a.created_at), "updated_at": _s(a.updated_at),
    }


def _job_out(j: ClinicAgentJob) -> dict:
    return {
        "id": str(j.id), "clinic_id": str(j.clinic_id),
        "type": j.kind, "kind": j.kind,
        "appointment_id": _s(j.appointment_id), "patient_phone": j.patient_phone,
        "run_at": _s(j.run_at), "status": j.status, "payload": j.payload or {},
        "attempts": j.attempts or 0, "last_error": j.last_error,
        "created_at": _s(j.created_at), "updated_at": _s(j.updated_at),
    }


def _user_out(u: User, tenant_id: uuid.UUID, role_code: str | None) -> dict:
    return {
        "id": str(u.id), "email": u.email, "full_name": u.full_name,
        "role": "admin" if u.is_admin else (role_code or "reception"),
        "is_admin": bool(u.is_admin),
    }


def _token_for(auth_user: User, tenant_id: uuid.UUID, role_code: str) -> str:
    return create_access_token(
        auth_user.id, tenant_id, role=role_code,
        auth_version=int(auth_user.auth_version or 0),
        expires_in=SESSION_TTL_SECONDS,
    )


async def _enqueue_appointment_jobs(
    session: AsyncSession, clinic: Clinic, appt: Appointment
) -> None:
    """Confirmation (now) + 24h/2h reminders for a confirmed appointment."""
    from app.modules.ai.agents.clinic.jobs import (
        enqueue_booking_confirmation as _enqueue_confirmation,
    )
    from app.modules.ai.agents.clinic.jobs import (
        schedule_reminders as _schedule_reminders,
    )
    from app.modules.ai.agents.clinic.tools._shared import ToolContext

    ctx = ToolContext(
        session=session, tenant_id=clinic.tenant_id, clinic=clinic,
        conversation_id=appt.conversation_id or uuid.uuid4(),
        patient_phone=appt.patient_phone, patient_name=appt.patient_name,
    )
    await _enqueue_confirmation(session, ctx, appt)
    await _schedule_reminders(session, ctx, appt)


async def _offer_waitlist_on_cancel(
    session: AsyncSession, clinic: Clinic, appt: Appointment
) -> None:
    """Dashboard ``slot.freed`` parity: offer the freed slot to the first
    waiting entry (the job runner sends the message)."""
    entry = (
        await session.execute(
            select(WaitlistEntry)
            .where(
                WaitlistEntry.tenant_id == clinic.tenant_id,
                WaitlistEntry.clinic_id == clinic.id,
                WaitlistEntry.status == "waiting",
            )
            .order_by(WaitlistEntry.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    if entry is None:
        return
    session.add(
        ClinicAgentJob(
            tenant_id=clinic.tenant_id, clinic_id=clinic.id,
            kind="waitlist_offer", appointment_id=appt.id,
            patient_phone=entry.patient_phone, run_at=datetime.now(UTC),
            status="pending",
            payload={"entry_id": str(entry.id), "phone": entry.patient_phone,
                     "starts_at": appt.starts_at.isoformat() if appt.starts_at else None},
        )
    )


# ---------------------------------------------------------------------- auth

class RegisterRequest(BaseModel):
    email: str
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = None
    clinic_name: str | None = None


class LoginRequest(BaseModel):
    email: str
    password: str


class ForgotRequest(BaseModel):
    email: str


class ResetRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


def _normalize_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(status_code=422, detail="invalid email address")
    return email


@router.post("/auth/register", status_code=201)
async def register(body: RegisterRequest, session: AsyncSession = Depends(_get_session)):
    """Create a user + tenant + clinic and sign in (first user is owner).

    One clinic per tenant (v1): registration provisions the tenant and
    its clinic in the same transaction, so a fresh account can use the
    dashboard immediately. ``is_admin`` is never settable here. The new
    clinic is seeded with the default services catalog (see
    ``_seed_default_catalog``) so the agent has something to quote and
    book from day one; seeding happens once here, at creation — never
    on login, and never over an existing catalog.
    """
    email = _normalize_email(body.email)
    existing = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="email already registered")
    tenant = Tenant(name=body.clinic_name or "My Clinic", lifecycle_state="active")
    session.add(tenant)
    await session.flush()
    user = User(
        email=email, full_name=(body.full_name or "").strip() or None,
        password_hash=hash_password(body.password), is_active=True, auth_version=0,
    )
    session.add(user)
    await session.flush()
    session.add(TenantUser(tenant_id=tenant.id, user_id=user.id, role_code="owner"))
    clinic = Clinic(
        tenant_id=tenant.id, name=body.clinic_name or "My Clinic",
        specialty="dental", timezone="Asia/Riyadh", currency="SAR",
    )
    session.add(clinic)
    await session.flush()
    await _seed_default_catalog(session, tenant.id, clinic.id, "dental")
    await session.commit()
    token = _token_for(user, tenant.id, "owner")
    return {
        "access_token": token, "token_type": "bearer",
        "user": _user_out(user, tenant.id, "owner"),
        "tenant_id": str(tenant.id), "clinic": await clinic_public(session, clinic),
    }


@router.post("/auth/login")
async def login(body: LoginRequest, session: AsyncSession = Depends(_get_session)):
    """Email + password sign-in. Wrong credentials are always 401 (no
    enumeration: unknown email and wrong password answer identically)."""
    email = _normalize_email(body.email)
    user = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="invalid email or password")
    membership = (
        await session.execute(
            select(TenantUser).where(TenantUser.user_id == user.id)
            .order_by(TenantUser.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    if membership is None and not user.is_admin:
        raise HTTPException(status_code=403, detail="account has no clinic membership")
    tenant_id = membership.tenant_id if membership else uuid.UUID(get_settings().default_tenant_id)
    role_code = "admin" if user.is_admin else (membership.role_code or "reception")
    token = _token_for(user, tenant_id, role_code)
    return {
        "access_token": token, "token_type": "bearer",
        "user": _user_out(user, tenant_id, role_code),
        "tenant_id": str(tenant_id),
    }


@router.post("/auth/logout")
async def logout(auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Invalidate every token for this user (bumps ``auth_version``)."""
    auth.user.auth_version = int(auth.user.auth_version or 0) + 1
    await session.commit()
    return {"ok": True}


@router.get("/auth/me")
async def me(auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    clinic = auth.clinic
    return {
        "user": _user_out(auth.user, auth.tenant_id, auth.role_code),
        "tenant_id": str(auth.tenant_id),
        "role": auth.role_code,
        "is_admin": auth.is_admin,
        "can_manage": auth.can_manage,
        "clinic": await clinic_public(session, clinic) if clinic else None,
    }


@router.post("/auth/forgot-password")
async def forgot_password(body: ForgotRequest, session: AsyncSession = Depends(_get_session)):
    """Request a password reset. Always ``{ok: true}`` (no enumeration).

    The reset token is stored as its SHA-256 hash with a 1-hour expiry,
    and — when the mailer is configured (``SMTP_HOST`` + ``DASHBOARD_URL``,
    see ``app/core/mailer.py``) — emailed to the user as a link to the
    dashboard's ``/reset-password?token=<token>`` page. The response is
    identical for unknown emails, inactive accounts, and mail failures,
    so nothing leaks whether an account exists. In ``DEV_MODE`` the token
    is also returned in the response for local dev / tests.
    """
    email = _normalize_email(body.email)
    user = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    result: dict = {"ok": True}
    if user is not None and user.is_active:
        token = create_password_reset_token()
        user.reset_token_hash = hash_reset_token(token)
        user.reset_expires_at = datetime.now(UTC) + timedelta(hours=1)
        await session.commit()
        if get_settings().dev_mode:
            result["reset_token"] = token
        # Sending runs off the event loop; it never raises and never
        # changes this response — a failed send is logged by the mailer.
        await anyio.to_thread.run_sync(
            send_password_reset_email, get_settings(), email, token
        )
    return result


@router.post("/auth/reset-password")
async def reset_password(body: ResetRequest, session: AsyncSession = Depends(_get_session)):
    """Consume a reset token: set the new password and revoke all sessions."""
    token_hash = hash_reset_token(body.token)
    user = (
        await session.execute(
            select(User).where(User.reset_token_hash == token_hash)
        )
    ).scalar_one_or_none()
    expires_at = user.reset_expires_at if user else None
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)  # SQLite returns naive
    if user is None or expires_at is None or datetime.now(UTC) > expires_at:
        raise HTTPException(status_code=400, detail="invalid or expired reset token")
    user.password_hash = hash_password(body.new_password)
    user.reset_token_hash = None
    user.reset_expires_at = None
    user.auth_version = int(user.auth_version or 0) + 1
    await session.commit()
    return {"ok": True}


# ------------------------------------------------------------------- session

@router.get("/session")
async def session_context(auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Dashboard ``getSessionContext``: who I am, what I may manage, my clinics."""
    if auth.is_admin:
        clinics = (
            await session.execute(select(Clinic).order_by(Clinic.created_at.desc()).limit(50))
        ).scalars().all()
    elif auth.clinic is not None:
        clinics = [auth.clinic]
    else:
        clinics = []
    return {
        "user": {
            "id": str(auth.user.id), "email": auth.user.email,
            "full_name": auth.user.full_name or auth.user.email,
            "role": auth.role_code,
            "clinic_id": str(clinics[0].id) if clinics else None,
            "staff_role": auth.role_code if not auth.is_admin else None,
        },
        "isAdmin": auth.is_admin,
        "canManage": auth.can_manage,
        "clinics": [await clinic_public(session, c) for c in clinics],
    }


# -------------------------------------------------------------------- clinics

class ClinicCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    specialty: str = "dental"
    timezone: str = "Asia/Riyadh"
    currency: str = "SAR"
    country: str = "sa"


# Default services catalog seeded for every newly created clinic, so the
# agent has something to quote and book from day one. Single source of
# truth for both provisioning paths: POST /api/clinics (admin) and
# POST /api/auth/register both seed from here — keep them identical.
# Prices are in the clinic currency (SAR for the v1 dental default),
# durations in minutes. The owner can edit/delete these afterwards in
# settings; seeding never touches an existing catalog.
DEFAULT_CATALOG = {
    "dental": {
        "services": (
            ("تنظيف وتلميع", 250, 30),
            ("حشو تجميلي", 350, 30),
            ("استشارة زراعة", 150, 30),
        ),
        "doctor": "د. شيرين العتيبي",
    },
    "derma": {
        "services": (
            ("استشارة جلدية", 200, 30),
            ("جلسة ليزر", 600, 30),
            ("تقشير كيميائي", 450, 30),
        ),
        "doctor": "د. لمى الحربي",
    },
}


async def _seed_default_catalog(session, tenant_id, clinic_id, specialty):
    """Seed the default services catalog (+ default doctor) for a new clinic.

    Runs once, at clinic creation only. If the clinic already has
    services (e.g. the owner edited the catalog in settings), this is a
    no-op — seeding never overwrites anything, and never runs on login.
    The default doctor is seeded alongside the services: a service with
    no ``doctor_ids`` means "every active doctor", and with zero doctors
    the agent could quote a price but never offer a booking slot.
    """
    already = (
        await session.execute(
            select(func.count())
            .select_from(ClinicService)
            .where(
                ClinicService.tenant_id == tenant_id,
                ClinicService.clinic_id == clinic_id,
            )
        )
    ).scalar_one()
    if already:
        return
    catalog = DEFAULT_CATALOG[specialty]
    for name, price, duration in catalog["services"]:
        session.add(ClinicService(
            tenant_id=tenant_id, clinic_id=clinic_id, name=name,
            price=price, duration_minutes=duration,
        ))
    session.add(Doctor(
        tenant_id=tenant_id, clinic_id=clinic_id, name=catalog["doctor"],
    ))


@router.get("/clinics")
async def list_clinics(auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Admin: all clinics (50). Anyone else: just their own clinic."""
    if auth.is_admin:
        clinics = (
            await session.execute(select(Clinic).order_by(Clinic.created_at.desc()).limit(50))
        ).scalars().all()
    elif auth.clinic is not None:
        clinics = [auth.clinic]
    else:
        clinics = []
    return {"clinics": [await clinic_public(session, c) for c in clinics]}


@router.post("/clinics", status_code=201)
async def create_clinic(
    body: ClinicCreateRequest, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Platform-admin clinic provisioning (dashboard ``createClinic``).

    Creates a fresh tenant + clinic with the dashboard's seed services
    and doctor for the specialty. Staff are linked afterwards via
    ``POST /api/staff``.
    """
    _require_admin(auth)
    if body.specialty not in ("dental", "derma"):
        raise HTTPException(status_code=422, detail="specialty must be dental or derma")
    from app.modules.ai.agents.clinic.countries import COUNTRY_CODES, apply_country

    if body.country not in COUNTRY_CODES:
        raise HTTPException(status_code=422, detail="unknown country code")
    tenant = Tenant(name=body.name, lifecycle_state="active")
    session.add(tenant)
    await session.flush()
    clinic = Clinic(
        tenant_id=tenant.id, name=body.name, specialty=body.specialty,
        timezone=body.timezone, currency=body.currency,
    )
    apply_country(clinic, body.country)
    session.add(clinic)
    await session.flush()
    await _seed_default_catalog(session, tenant.id, clinic.id, body.specialty)
    await _audit(session, auth, action="clinic.created", resource_type="clinic",
                 resource_id=str(clinic.id), details=f"{clinic.name} · {body.specialty}")
    await session.commit()
    return await clinic_public(session, clinic)


@router.get("/clinics/{clinic_id}")
async def get_clinic(clinic_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    clinic = await _resolve_clinic(session, auth, clinic_id)
    return await clinic_public(session, clinic)


@router.get("/clinics/{clinic_id}/whatsapp/status")
async def get_whatsapp_status(
    clinic_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)
):
    """WhatsApp connection status for the settings screen (review-2 item 6).

    The SAME unified answer the worker uses
    (``worker.whatsapp_connection_status``), so the screen can never
    show "connected" while the worker skips for no credentials — and
    vice versa. ``connected`` is true only when the send number AND
    the access token are both present and agree. No secret is ever
    returned: ``phone_number_id`` values are routing data (already in
    ``clinic_public``), and the token source is named, never valued.
    ``reason`` is ``connected`` / ``no_number`` / ``no_token`` /
    ``number_mismatch``.
    """
    from app.modules.conversations.worker import whatsapp_connection_status

    clinic = await _resolve_clinic(session, auth, clinic_id)
    status = await whatsapp_connection_status(session, clinic.tenant_id)
    return {
        "clinic_id": str(clinic.id),
        "connected": status["connected"],
        "reason": status["reason"],
        "phone_number_id": status["phone_number_id"],
        "saved_phone_number_id": status["saved_phone_number_id"],
        "credential_phone_number_id": status["credential_phone_number_id"],
        "token_source": status["token_source"],
        "number_source": status["number_source"],
        "display_name": status["display_name"],
    }


_CLINIC_SCALARS = (
    "name", "specialty", "timezone", "currency",
    "response_language", "greeting", "persona_prompt", "show_prices",
    "handoff_enabled", "deposit_policy", "working_hours", "branches",
    "insurance", "payment_methods", "policies", "status",
    "whatsapp_phone_number_id", "whatsapp_display", "booking_link_url",
    "review_link", "retention_days", "group_name", "size", "plan", "slug",
    "modules", "module_settings", "limits", "sheet_id", "storage_adapter",
)
# "dialect" is deliberately NOT a scalar: it follows the country (see
# countries.apply_country) and can only change via the "country" patch
# below. "country" is handled separately for the same reason.


class ClinicPatchRequest(BaseModel):
    patch: dict = Field(default_factory=dict)

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _validate_working_hours(value) -> list:
    """Normalize a doctor/clinic ``working_hours`` list.

    Rows are ``{weekday, open, close}`` with ``weekday`` in Python
    numbering (Monday = 0) — the same shape the agent's
    ``_slot_within_hours`` reads. ``open``/``close`` are ``HH:MM`` or
    empty (no hours that day). Anything else is a 422: a malformed
    row must never silently become "no hours" and block bookings.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise HTTPException(status_code=422, detail="working_hours must be a list")
    out = []
    for row in value:
        if not isinstance(row, dict):
            raise HTTPException(status_code=422, detail="working_hours rows must be objects")
        weekday = row.get("weekday")
        if isinstance(weekday, bool) or weekday is None:
            raise HTTPException(status_code=422, detail="working_hours weekday must be 0-6 (Monday=0)")
        try:
            weekday = int(weekday)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="working_hours weekday must be 0-6 (Monday=0)") from None
        if not 0 <= weekday <= 6:
            raise HTTPException(status_code=422, detail="working_hours weekday must be 0-6 (Monday=0)")
        open_at = str(row.get("open") or "")
        close_at = str(row.get("close") or "")
        if (open_at and not _TIME_RE.match(open_at)) or (close_at and not _TIME_RE.match(close_at)):
            raise HTTPException(status_code=422, detail="working_hours open/close must be HH:MM")
        out.append({"weekday": weekday, "open": open_at, "close": close_at})
    return out


def _validate_days_off(value) -> list:
    """Normalize a doctor ``days_off`` list of ``YYYY-MM-DD`` dates."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise HTTPException(status_code=422, detail="days_off must be a list")
    out = []
    for item in value:
        text = str(item or "").strip()
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=422, detail="days_off entries must be YYYY-MM-DD dates") from None
        out.append(text)
    return out



@router.patch("/clinics/{clinic_id}")
async def update_clinic(
    clinic_id: str, body: ClinicPatchRequest, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``updateClinic`` (manager+). ``patch.whatsapp_token`` is
    rejected outright (P0-6); ``services`` / ``doctors`` / ``faq`` lists
    replace the clinic's rows; everything else is an allow-listed scalar.
    """
    _require_manage(auth)
    clinic = await _resolve_clinic(session, auth, clinic_id)
    patch = body.patch or {}
    if "whatsapp_token" in patch:
        raise HTTPException(
            status_code=422,
            detail="whatsapp_token is never stored on the clinic — set it as a server secret",
        )
    if patch.get("specialty") not in (None, "dental", "derma"):
        raise HTTPException(status_code=422, detail="specialty must be dental or derma")
    if patch.get("status") not in (None, "active", "paused", "draft"):
        raise HTTPException(status_code=422, detail="status must be active, paused or draft")
    # Clinic-level working hours go through the same validation as the
    # per-doctor rows (a malformed row must 422, not silently drop).
    if "working_hours" in patch:
        patch["working_hours"] = _validate_working_hours(patch.get("working_hours"))
    changed: list[str] = []
    if "country" in patch:
        # Country is validated first and derives dialect + reply
        # language (countries.apply_country). A direct "dialect" in the
        # patch is ignored — the dialect follows the country only.
        from app.modules.ai.agents.clinic.countries import COUNTRY_CODES, apply_country

        if patch["country"] not in COUNTRY_CODES:
            raise HTTPException(status_code=422, detail="unknown country code")
        apply_country(clinic, patch["country"])
        changed.append("country")
    for key in _CLINIC_SCALARS:
        if key in patch:
            setattr(clinic, key, patch[key])
            changed.append(key)
    if "services" in patch:
        # The replace hard-deletes every service row: tombstone each
        # one first, or the desktop delta sync would never learn the
        # old ids vanished (the new rows arrive with new ids).
        for (old_id,) in (await session.execute(
            select(ClinicService.id).where(
                ClinicService.tenant_id == clinic.tenant_id,
                ClinicService.clinic_id == clinic.id,
            )
        )).all():
            await record_sync_deletion(session, clinic.tenant_id, "services", old_id)
        await session.execute(
            sa_delete(ClinicService).where(
                ClinicService.tenant_id == clinic.tenant_id,
                ClinicService.clinic_id == clinic.id,
            )
        )
        for item in patch.get("services") or []:
            if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                raise HTTPException(status_code=422, detail="every service needs a name")
            session.add(ClinicService(
                tenant_id=clinic.tenant_id, clinic_id=clinic.id,
                name=str(item["name"]).strip(),
                description=item.get("description"),
                price=item.get("price"),
                duration_minutes=int(item.get("duration_minutes") or 30),
                is_active=bool(item.get("is_active", True)),
            ))
        changed.append("services")
    if "doctors" in patch:
        # Same tombstoning as services above: the replace hard-deletes.
        for (old_id,) in (await session.execute(
            select(Doctor.id).where(
                Doctor.tenant_id == clinic.tenant_id,
                Doctor.clinic_id == clinic.id,
            )
        )).all():
            await record_sync_deletion(session, clinic.tenant_id, "doctors", old_id)
        await session.execute(
            sa_delete(Doctor).where(
                Doctor.tenant_id == clinic.tenant_id,
                Doctor.clinic_id == clinic.id,
            )
        )
        for item in patch.get("doctors") or []:
            if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                raise HTTPException(status_code=422, detail="every doctor needs a name")
            session.add(Doctor(
                tenant_id=clinic.tenant_id, clinic_id=clinic.id,
                name=str(item["name"]).strip(), title=item.get("title"),
                # The replace used to drop these two fields, so hours and
                # days off edited in settings never reached the database
                # (and the agent kept booking from the clinic hours).
                working_hours=_validate_working_hours(item.get("working_hours")),
                days_off=_validate_days_off(item.get("days_off")),
                specialty=item.get("specialty"),
                is_active=bool(item.get("is_active", True)),
            ))
        changed.append("doctors")
    if "faq" in patch:
        await session.execute(
            sa_delete(ClinicKnowledgeItem).where(
                ClinicKnowledgeItem.tenant_id == clinic.tenant_id,
                ClinicKnowledgeItem.clinic_id == clinic.id,
                ClinicKnowledgeItem.source_type == "faq",
            )
        )
        for item in patch.get("faq") or []:
            if not isinstance(item, dict) or not str(item.get("q") or "").strip():
                continue
            session.add(ClinicKnowledgeItem(
                tenant_id=clinic.tenant_id, clinic_id=clinic.id,
                title=str(item["q"]).strip(), content=str(item.get("a") or ""),
                source_type="faq", visibility="customer_facing",
            ))
        changed.append("faq")
    # ``agent_persona`` is the dashboard's name for ``persona_prompt``.
    if "agent_persona" in patch:
        clinic.persona_prompt = patch["agent_persona"]
        changed.append("agent_persona")
    await _audit(session, auth, action="clinic.updated", resource_type="clinic",
                 resource_id=str(clinic.id), details=", ".join(changed))
    await session.commit()
    return await clinic_public(session, clinic)


class ModulesRequest(BaseModel):
    modules: list[str] = Field(default_factory=list)
    storage_adapter: str | None = None
    plan: str | None = None


@router.post("/clinics/{clinic_id}/modules")
async def save_modules(
    clinic_id: str, body: ModulesRequest, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``saveModules`` (admin only). Unknown module ids are
    refused (``{ok: false, refused}``) instead of stored; the storage
    adapter is validated against the two the dashboard knows."""
    _require_admin(auth)
    clinic = await _resolve_clinic(session, auth, clinic_id)
    modules = list(dict.fromkeys(body.modules or []))
    refused = [{"module": m, "missing": ["unknown module"]} for m in modules if m not in KNOWN_MODULES]
    adapter = body.storage_adapter or clinic.storage_adapter or "embedded"
    if adapter not in ("embedded", "google_sheets"):
        refused.append({"module": "storage", "missing": ["unknown storage adapter"]})
    if refused:
        return {"ok": False, "refused": refused}
    clinic.modules = modules
    clinic.storage_adapter = adapter
    if body.plan in ("starter", "standard", "premium"):
        clinic.plan = body.plan
    clinic.status = "active"
    await _audit(session, auth, action="modules.updated", resource_type="clinic",
                 resource_id=str(clinic.id), details=", ".join(modules))
    await session.commit()
    return {"ok": True, "clinic": await clinic_public(session, clinic)}


# ------------------------------------------------------- services & doctors

class ServiceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    price: float | None = None
    duration_minutes: int = 30
    prep_instructions: str | None = None
    aftercare: str | None = None
    doctor_ids: list[str] = Field(default_factory=list)
    is_active: bool = True
    # Desktop outbox replay key: a retried create carrying the same key
    # returns the already-created row (200) instead of a second service.
    idempotency_key: str | None = Field(default=None, max_length=128)


@router.get("/clinics/{clinic_id}/services")
async def list_services(clinic_id: str, since: str | None = None, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    clinic = await _resolve_clinic(session, auth, clinic_id)
    return {"services": await _services_of(session, clinic, _parse_since(since))}


@router.post("/clinics/{clinic_id}/services", status_code=201)
async def create_service(clinic_id: str, body: ServiceRequest, response: Response, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    from sqlalchemy.exc import IntegrityError

    _require_manage(auth)
    clinic = await _resolve_clinic(session, auth, clinic_id)
    # Idempotent retry: the same key already created this service.
    if body.idempotency_key:
        existing = (await session.execute(
            select(ClinicService).where(
                ClinicService.tenant_id == clinic.tenant_id,
                ClinicService.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none()
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "name": existing.name, "price": _s(existing.price),
                    "duration_minutes": existing.duration_minutes, "is_active": existing.is_active}
    row = ClinicService(
        tenant_id=clinic.tenant_id, clinic_id=clinic.id, name=body.name,
        description=body.description, price=body.price,
        duration_minutes=body.duration_minutes,
        prep_instructions=body.prep_instructions, aftercare=body.aftercare,
        doctor_ids=body.doctor_ids, is_active=body.is_active,
        idempotency_key=body.idempotency_key,
    )
    # The partial unique index on (tenant, idempotency_key) is the
    # backstop for a race past the lookup: the savepoint rolls back
    # ONLY this insert, and the caller gets the existing row.
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        existing = (await session.execute(
            select(ClinicService).where(
                ClinicService.tenant_id == clinic.tenant_id,
                ClinicService.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none() if body.idempotency_key else None
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "name": existing.name, "price": _s(existing.price),
                    "duration_minutes": existing.duration_minutes, "is_active": existing.is_active}
        raise
    await session.commit()
    return {"id": str(row.id), "name": row.name, "price": _s(row.price),
            "duration_minutes": row.duration_minutes, "is_active": row.is_active}


@router.patch("/services/{service_id}")
async def update_service(service_id: str, body: dict, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    _require_manage(auth)
    sid = _parse_uuid(service_id)
    row = (await session.execute(select(ClinicService).where(ClinicService.id == sid))).scalar_one_or_none() if sid else None
    if row is None or (not auth.is_admin and row.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="service not found")
    for key in ("name", "description", "price", "duration_minutes", "prep_instructions",
                "aftercare", "doctor_ids", "is_active"):
        if key in body:
            setattr(row, key, body[key])
    await session.commit()
    return {"id": str(row.id), "name": row.name, "price": _s(row.price),
            "duration_minutes": row.duration_minutes, "is_active": row.is_active}


@router.delete("/services/{service_id}")
async def delete_service(service_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    _require_manage(auth)
    sid = _parse_uuid(service_id)
    row = (await session.execute(select(ClinicService).where(ClinicService.id == sid))).scalar_one_or_none() if sid else None
    if row is None or (not auth.is_admin and row.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="service not found")
    # Hard delete: leave a tombstone so the desktop delta sync learns
    # the row vanished (a `since` filter alone could never surface it).
    await record_sync_deletion(session, row.tenant_id, "services", row.id)
    await session.delete(row)
    await session.commit()
    return {"ok": True}


class DoctorRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    title: str | None = None
    specialty: str | None = None
    working_hours: list = Field(default_factory=list)
    days_off: list = Field(default_factory=list)
    is_active: bool = True
    # Desktop outbox replay key: a retried create carrying the same key
    # returns the already-created row (200) instead of a second doctor.
    idempotency_key: str | None = Field(default=None, max_length=128)


@router.get("/clinics/{clinic_id}/doctors")
async def list_doctors(clinic_id: str, since: str | None = None, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    clinic = await _resolve_clinic(session, auth, clinic_id)
    return {"doctors": await _doctors_of(session, clinic, _parse_since(since))}


@router.post("/clinics/{clinic_id}/doctors", status_code=201)
async def create_doctor(clinic_id: str, body: DoctorRequest, response: Response, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    from sqlalchemy.exc import IntegrityError

    _require_manage(auth)
    clinic = await _resolve_clinic(session, auth, clinic_id)
    # Idempotent retry: the same key already created this doctor.
    if body.idempotency_key:
        existing = (await session.execute(
            select(Doctor).where(
                Doctor.tenant_id == clinic.tenant_id,
                Doctor.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none()
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "name": existing.name, "title": existing.title, "is_active": existing.is_active}
    row = Doctor(
        tenant_id=clinic.tenant_id, clinic_id=clinic.id, name=body.name,
        title=body.title, specialty=body.specialty,
        working_hours=_validate_working_hours(body.working_hours),
        days_off=_validate_days_off(body.days_off),
        is_active=body.is_active,
        idempotency_key=body.idempotency_key,
    )
    # Same savepoint pattern as create_service: the partial unique
    # index is the backstop for a race past the lookup.
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        existing = (await session.execute(
            select(Doctor).where(
                Doctor.tenant_id == clinic.tenant_id,
                Doctor.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none() if body.idempotency_key else None
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "name": existing.name, "title": existing.title, "is_active": existing.is_active}
        raise
    await session.commit()
    return {"id": str(row.id), "name": row.name, "title": row.title, "is_active": row.is_active}


@router.patch("/doctors/{doctor_id}")
async def update_doctor(doctor_id: str, body: dict, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    _require_manage(auth)
    did = _parse_uuid(doctor_id)
    row = (await session.execute(select(Doctor).where(Doctor.id == did))).scalar_one_or_none() if did else None
    if row is None or (not auth.is_admin and row.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="doctor not found")
    for key in ("name", "title", "specialty", "working_hours", "days_off", "is_active"):
        if key in body:
            if key == "working_hours":
                row.working_hours = _validate_working_hours(body[key])
            elif key == "days_off":
                row.days_off = _validate_days_off(body[key])
            else:
                setattr(row, key, body[key])
    await session.commit()
    return {"id": str(row.id), "name": row.name, "title": row.title, "is_active": row.is_active}


@router.delete("/doctors/{doctor_id}")
async def delete_doctor(doctor_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    _require_manage(auth)
    did = _parse_uuid(doctor_id)
    row = (await session.execute(select(Doctor).where(Doctor.id == did))).scalar_one_or_none() if did else None
    if row is None or (not auth.is_admin and row.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="doctor not found")
    # Hard delete: leave a tombstone for the desktop delta sync.
    await record_sync_deletion(session, row.tenant_id, "doctors", row.id)
    await session.delete(row)
    await session.commit()
    return {"ok": True}


# ------------------------------------------------------------- appointments

class AppointmentCreateRequest(BaseModel):
    patient_phone: str = Field(min_length=3, max_length=31)
    patient_name: str | None = None
    doctor_id: str | None = None
    doctor_name: str | None = None
    service_id: str | None = None
    service_name: str | None = None
    price: float | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    status: str = "confirmed"
    source: str = "staff"
    notes: str | None = None
    conversation_id: str | None = None
    preferred_time: str | None = None
    # Idempotency key for this booking (client-generated, one per
    # booking): a retried call carrying the same key returns the
    # already-created appointment (200) instead of booking twice.
    idempotency_key: str | None = Field(default=None, max_length=128)


@router.get("/appointments")
async def list_appointments(
    date: str | None = None, status: str | None = None,
    from_date: str | None = None, to_date: str | None = None,
    limit: int = 100, clinic_id: str | None = None,
    since: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``listAppointments``: one day's items + open requests.

    ``date`` returns that day's appointments plus ``requests`` (status
    ``requested``, any date); without ``date`` it returns the filtered
    list (``status`` / ``from_date`` / ``to_date``). ``since`` (ISO-8601)
    is the desktop delta watermark: only rows with ``updated_at`` at or
    after it are returned.
    """
    clinic = await _resolve_clinic(session, auth, clinic_id)
    since_dt = _parse_since(since)
    stmt = select(Appointment).where(
        Appointment.tenant_id == clinic.tenant_id,
        Appointment.clinic_id == clinic.id,
    )
    if since_dt is not None:
        stmt = stmt.where(Appointment.updated_at >= since_dt)
    if status:
        if status not in APPOINTMENT_STATUSES:
            raise HTTPException(status_code=422, detail="invalid status")
        stmt = stmt.where(Appointment.status == status)
    if date:
        start, end = _clinic_day_range(date, clinic.timezone)
        stmt = stmt.where(Appointment.starts_at >= start, Appointment.starts_at < end)
    if from_date:
        start, _ = _clinic_day_range(from_date, clinic.timezone)
        stmt = stmt.where(Appointment.starts_at >= start)
    if to_date:
        _, end = _clinic_day_range(to_date, clinic.timezone)
        stmt = stmt.where(Appointment.starts_at < end)
    rows = (
        await session.execute(
            stmt.order_by(Appointment.starts_at.asc().nullslast(),
                          Appointment.created_at.desc()).limit(min(max(limit, 1), 500))
        )
    ).scalars().all()
    out: dict = {"appointments": [_appointment_out(a) for a in rows]}
    if date:
        reqs = (
            await session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == clinic.tenant_id,
                    Appointment.clinic_id == clinic.id,
                    Appointment.status == "requested",
                ).order_by(Appointment.created_at.desc()).limit(20)
            )
        ).scalars().all()
        out["date"] = date
        out["requests"] = [_appointment_out(a) for a in reqs]
    return out


@router.post("/appointments", status_code=201)
async def create_appointment(
    body: AppointmentCreateRequest, response: Response,
    clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Staff booking. A confirmed appointment with a start time enqueues
    its confirmation + reminder jobs; a booking with no ``starts_at``
    is a ``requested`` booking request (status forced to ``requested``).

    Validation is the ONE shared rulebook with the agent path
    (``app.modules.ai.agents.clinic.booking_validation``): a past slot
    is 422, a slot outside the doctor's (or, for a doctor-less booking,
    the clinic's) working hours or overlapping another confirmed or
    requested appointment for the same doctor is 409, and the
    check+insert is serialized per doctor+day with a PostgreSQL
    advisory lock. A retried call carrying the same ``idempotency_key``
    returns the already-created row (200, no second booking); a race
    that slips past the check hits the partial unique index and is a
    409, not a 500.
    """
    from sqlalchemy.exc import IntegrityError

    from app.modules.ai.agents.clinic import booking_validation as _bv

    clinic = await _resolve_clinic(session, auth, clinic_id)
    status = body.status if body.status in APPOINTMENT_STATUSES else "confirmed"
    if body.starts_at is None:
        status = "requested"
    service = None
    if body.service_id:
        sid = _parse_uuid(body.service_id)
        service = (await session.execute(
            select(ClinicService).where(ClinicService.id == sid))).scalar_one_or_none() if sid else None
        if service is None or service.clinic_id != clinic.id:
            raise HTTPException(status_code=422, detail="unknown service for this clinic")
    doctor = None
    if body.doctor_id:
        did = _parse_uuid(body.doctor_id)
        doctor = (await session.execute(
            select(Doctor).where(Doctor.id == did))).scalar_one_or_none() if did else None
        if doctor is None or doctor.clinic_id != clinic.id:
            raise HTTPException(status_code=422, detail="unknown doctor for this clinic")
    starts_at = body.starts_at
    ends_at = body.ends_at
    if starts_at is not None and ends_at is None:
        minutes = service.duration_minutes if service else 30
        ends_at = starts_at + timedelta(minutes=minutes)
    # Storage stays UTC (the agent's booking path does the same):
    # ``create_appointment`` used to store the raw wall time, so on
    # SQLite a 10:00 Riyadh booking read back as a naive 10:00 and every
    # later instant comparison (the reschedule clash check, the agent's
    # busy intervals) was off by the clinic's offset. A naive value is
    # read as clinic-local, like the agent's ``_parse_starts_at``.
    starts_at = _as_utc(starts_at, clinic.timezone)
    ends_at = _as_utc(ends_at, clinic.timezone)
    # Idempotent retry: the same key already booked this appointment.
    if body.idempotency_key:
        existing = await _bv.find_by_idempotency_key(
            session, tenant_id=clinic.tenant_id, clinic_id=clinic.id,
            idempotency_key=body.idempotency_key)
        if existing is not None:
            response.status_code = 200
            return _appointment_out(existing)
    if status in ("confirmed", "requested") and starts_at is not None:
        # ONE rulebook with the agent path (booking_validation): past is
        # 422, outside working hours or an overlapping appointment is 409.
        try:
            await _bv.validate_slot(
                session, tenant_id=clinic.tenant_id, clinic=clinic,
                doctor=doctor, starts=starts_at, ends=ends_at)
        except _bv.SlotRejected as rejected:
            if rejected.reason == "past":
                raise HTTPException(status_code=422, detail="cannot book a past time") from rejected
            if rejected.reason == "outside_hours":
                raise HTTPException(
                    status_code=409,
                    detail="outside the doctor's working hours"
                    if doctor is not None
                    else "outside the clinic's working hours") from rejected
            raise HTTPException(status_code=409, detail="slot already booked") from rejected
    appt = Appointment(
        tenant_id=clinic.tenant_id, clinic_id=clinic.id,
        patient_phone=body.patient_phone, patient_name=body.patient_name,
        doctor_id=doctor.id if doctor else None,
        doctor_name=body.doctor_name or (doctor.name if doctor else None),
        service_id=service.id if service else None,
        service_name=body.service_name or (service.name if service else None),
        price=body.price if body.price is not None else (service.price if service else None),
        starts_at=starts_at, ends_at=ends_at, status=status,
        source=body.source or "staff", notes=body.notes,
        conversation_id=_parse_uuid(body.conversation_id),
        preferred_time=body.preferred_time,
        idempotency_key=body.idempotency_key,
    )
    # The insert is the last line of defense against a double booking:
    # the partial unique index on (clinic, doctor, starts_at) fires if
    # another booking slipped through. A savepoint rolls back ONLY this
    # insert, and the caller gets a 409 instead of a 500.
    try:
        async with session.begin_nested():
            session.add(appt)
            await session.flush()
    except IntegrityError:
        raise HTTPException(status_code=409, detail="slot already booked") from None
    if status == "confirmed" and starts_at is not None:
        await _enqueue_appointment_jobs(session, clinic, appt)
    await _audit(session, auth, action="appointment.created", resource_type="appointment",
                 resource_id=str(appt.id), details=status)
    await session.commit()
    return _appointment_out(appt)


@router.get("/appointments/{appointment_id}")
async def get_appointment(appointment_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    aid = _parse_uuid(appointment_id)
    appt = (await session.execute(select(Appointment).where(Appointment.id == aid))).scalar_one_or_none() if aid else None
    if appt is None or (not auth.is_admin and appt.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="appointment not found")
    return _appointment_out(appt)


@router.patch("/appointments/{appointment_id}")
async def update_appointment(
    appointment_id: str, body: dict, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``setAppointmentStatus`` (manager/admin only, audit
    P0-1). Status ``no_show`` goes through ``mark_no_show`` so the
    follow-up job is enqueued; ``cancelled`` offers the freed slot to
    the waitlist and cancels pending reminder jobs for the appointment.

    Slot fields are FORBIDDEN here (review-2 P1-4, stricter than the
    validate-on-PATCH rule the finish-sale-ready merge added): any
    ``starts_at`` / ``ends_at`` / ``doctor_id`` / ``service_id`` key in
    the body is a 422 pointing at the dedicated reschedule endpoint
    (``POST /api/appointments/{id}/reschedule``), even when the value
    equals the current one — PATCH is not a slot endpoint at all, so
    there is no second, half-validated way to move an appointment.
    Only non-slot fields are allowed: ``status`` transitions (already
    validated) plus ``notes``, ``patient_name``, ``service_name``,
    ``doctor_name``, ``price`` and ``preferred_time``.

    Idempotency (desktop outbox replay): a body carrying
    ``idempotency_key`` equal to the key of the last PATCH applied to
    this row returns the current row without re-applying anything.
    Even without a key a replay is safe: the cancel side effects only
    fire on an actual transition INTO ``cancelled`` (``no_show`` was
    already guarded inside ``mark_no_show``), so setting the same
    status twice never double-offers the freed slot.
    """
    from app.modules.ai.agents.clinic.jobs import cancel_pending_jobs

    _require_manage(auth)
    aid = _parse_uuid(appointment_id)
    appt = (await session.execute(select(Appointment).where(Appointment.id == aid))).scalar_one_or_none() if aid else None
    if appt is None or (not auth.is_admin and appt.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="appointment not found")
    # Slot fields are forbidden on PATCH, full stop — before any
    # mutation, so a body mixing a status change with a slot change
    # applies neither half. The reschedule endpoint owns every slot
    # move (time, doctor and service), with the shared rulebook.
    _slot_keys = [key for key in ("starts_at", "ends_at", "doctor_id", "service_id") if key in body]
    if _slot_keys:
        raise HTTPException(
            status_code=422,
            detail=(
                "cannot change " + ", ".join(_slot_keys) + " with PATCH — "
                "use POST /api/appointments/" + str(appt.id) + "/reschedule instead"
            ),
        )
    # Idempotent retry of the last PATCH on this row.
    patch_key = body.get("idempotency_key")
    if patch_key is not None and appt.patch_idempotency_key == patch_key:
        return _appointment_out(appt)
    clinic = (await session.execute(select(Clinic).where(Clinic.id == appt.clinic_id))).scalar_one()
    new_status = body.get("status")
    if new_status is not None:
        if new_status not in APPOINTMENT_STATUSES:
            raise HTTPException(status_code=422, detail="invalid status")
        if new_status == "no_show":
            from app.modules.ai.agents.clinic.jobs import mark_no_show
            await mark_no_show(session, appt.tenant_id, appt.clinic_id, appt.id)
        else:
            # Cancel side effects fire ONLY on a real transition: a
            # replayed cancel (same status, with or without a key)
            # must not offer the freed slot a second time.
            was_cancelled = appt.status == "cancelled"
            appt.status = new_status
            if new_status == "cancelled" and not was_cancelled:
                # Cancel EVERY pending job for the appointment first
                # (confirmation, reminders, post-visit, review, treatment
                # and no-show follow-ups) — the old code hard-deleted only
                # the two reminders and left the rest to fire. Only then
                # offer the freed slot to the waitlist, so the fresh
                # waitlist_offer job is not cancelled with the rest.
                # Flipping jobs to "cancelled" (not deleting them) is
                # what the desktop delta feed needs: the rows surface
                # via updated_at, so no sync tombstones are required.
                await cancel_pending_jobs(session, appt.id)
                await _offer_waitlist_on_cancel(session, clinic, appt)
        await _audit(session, auth, action=f"appointment.{new_status}",
                     resource_type="appointment", resource_id=str(appt.id))
    # Non-slot fields only (slot fields were rejected above): display
    # names ride along without their ids — the ids themselves can only
    # change via the reschedule endpoint.
    for key in ("notes", "patient_name", "service_name",
                "doctor_name", "price", "preferred_time"):
        if key in body and body[key] is not None:
            setattr(appt, key, body[key])
    # Remember the replay key of this PATCH so a retried call with the
    # same key is a no-op (checked at the top of this handler).
    # NOTE: the desktop slot-move block that used to live here is gone
    # on purpose — PATCH no longer moves slots (review-2 P1-4 rejects
    # starts_at/ends_at/doctor_id/service_id with 422); the reschedule
    # endpoint owns every slot move.
    if patch_key is not None:
        appt.patch_idempotency_key = patch_key
    await session.commit()
    return _appointment_out(appt)


@router.post("/appointments/{appointment_id}/cancel")
async def cancel_appointment(appointment_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    return await update_appointment(appointment_id, {"status": "cancelled"}, auth, session)


class RescheduleRequest(BaseModel):
    starts_at: datetime
    ends_at: datetime | None = None
    doctor_id: str | None = None
    service_id: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)
    notes: str | None = None


@router.post("/appointments/{appointment_id}/reschedule")
async def reschedule_appointment(
    appointment_id: str, body: RescheduleRequest,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Dashboard calendar reschedule (manager+).

    Validates the new slot with the ONE shared rulebook
    (``app.modules.ai.agents.clinic.booking_validation``) — the same
    rules as the agent's ``_reschedule_appointment`` and the manual
    booking path: past slots are 422, a slot outside the doctor's (or,
    for a doctor-less move, the clinic's) working hours or overlapping
    another confirmed or requested appointment for the same doctor is
    409, and a retried call carrying the same ``idempotency_key``
    returns the already-moved row instead of moving it again. The
    moved appointment's old reminders are cancelled and fresh
    confirmation + reminder jobs are armed for the new time.
    """
    from sqlalchemy.exc import IntegrityError

    from app.modules.ai.agents.clinic import booking_validation as _bv
    from app.modules.ai.agents.clinic.jobs import cancel_pending_jobs
    from app.modules.ai.agents.clinic.tools._shared import as_utc_aware

    _require_manage(auth)
    aid = _parse_uuid(appointment_id)
    appt = (await session.execute(select(Appointment).where(Appointment.id == aid))).scalar_one_or_none() if aid else None
    if appt is None or (not auth.is_admin and appt.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="appointment not found")
    clinic = (await session.execute(select(Clinic).where(Clinic.id == appt.clinic_id))).scalar_one()

    # Idempotent retry: the same key already moved this appointment.
    if body.idempotency_key and appt.reschedule_idempotency_key == body.idempotency_key:
        return _appointment_out(appt)

    if appt.status not in ("confirmed", "requested"):
        raise HTTPException(
            status_code=409, detail=f"cannot reschedule a {appt.status} appointment")

    now = _bv.clinic_now(clinic.timezone)
    starts = _bv.parse_starts_at(body.starts_at.isoformat(), now=now)
    # Already at exactly the requested time: a no-op, not a second move
    # (covers a retry whose first attempt committed but lost the reply).
    if appt.status == "confirmed" and appt.starts_at is not None and as_utc_aware(appt.starts_at) == starts.astimezone(UTC):
        return _appointment_out(appt)
    if starts <= now:
        raise HTTPException(status_code=422, detail="cannot reschedule to a past time")

    # Doctor / service: the new ones when given, else the existing ones.
    doctor = None
    if body.doctor_id:
        did = _parse_uuid(body.doctor_id)
        doctor = (await session.execute(select(Doctor).where(Doctor.id == did))).scalar_one_or_none() if did else None
        if doctor is None or doctor.clinic_id != clinic.id:
            raise HTTPException(status_code=422, detail="unknown doctor for this clinic")
    elif appt.doctor_id is not None:
        doctor = (await session.execute(select(Doctor).where(Doctor.id == appt.doctor_id))).scalar_one_or_none()
    service = None
    if body.service_id:
        sid = _parse_uuid(body.service_id)
        service = (await session.execute(select(ClinicService).where(ClinicService.id == sid))).scalar_one_or_none() if sid else None
        if service is None or service.clinic_id != clinic.id:
            raise HTTPException(status_code=422, detail="unknown service for this clinic")
    elif appt.service_id is not None:
        service = (await session.execute(select(ClinicService).where(ClinicService.id == appt.service_id))).scalar_one_or_none()

    if body.ends_at is not None:
        ends = _bv.parse_starts_at(body.ends_at.isoformat(), now=now)
        if ends <= starts:
            raise HTTPException(status_code=422, detail="ends_at must be after starts_at")
    else:
        if service is not None:
            minutes = service.duration_minutes
        elif appt.starts_at is not None and appt.ends_at is not None:
            minutes = int((as_utc_aware(appt.ends_at) - as_utc_aware(appt.starts_at)).total_seconds() // 60) or 30
        else:
            minutes = 30
        ends = starts + timedelta(minutes=minutes)

    doctor_id = doctor.id if doctor else None
    # ONE rulebook with the agent path and the manual booking path
    # (booking_validation): past is 422 (checked above too, before the
    # doctor/service lookup, so the precedence is unchanged),
    # outside working hours or an overlapping confirmed/requested
    # appointment for the same doctor — or, for a doctor-less move,
    # another doctor-less one — is 409. The advisory lock serializes
    # this move per doctor+day, and the appointment itself is excluded
    # from the overlap check. The partial unique index on (clinic,
    # doctor, starts_at) is the backstop for anything that slips
    # through, including a requested row holding the same slot.
    try:
        await _bv.validate_slot(
            session, tenant_id=clinic.tenant_id, clinic=clinic,
            doctor=doctor, starts=starts, ends=ends,
            exclude_appointment_id=appt.id, now=now)
    except _bv.SlotRejected as rejected:
        if rejected.reason == "past":
            raise HTTPException(status_code=422, detail="cannot reschedule to a past time") from rejected
        if rejected.reason == "outside_hours":
            raise HTTPException(
                status_code=409,
                detail="new time is outside the doctor's working hours"
                if doctor is not None
                else "new time is outside the clinic's working hours") from rejected
        raise HTTPException(status_code=409, detail="slot already booked") from rejected

    # The update can still collide at the DB level (another booking took
    # the slot after our check): the partial unique index fires, and the
    # savepoint rolls back ONLY this move.
    try:
        async with session.begin_nested():
            appt.starts_at = starts.astimezone(UTC)
            appt.ends_at = ends.astimezone(UTC)
            appt.status = "confirmed"
            appt.doctor_id = doctor_id
            if doctor is not None:
                appt.doctor_name = doctor.name
            if service is not None:
                appt.service_id = service.id
                appt.service_name = service.name
            if body.idempotency_key:
                appt.reschedule_idempotency_key = body.idempotency_key
            if body.notes is not None:
                appt.notes = body.notes
            await session.flush()
    except IntegrityError:
        raise HTTPException(status_code=409, detail="slot already booked") from None
    # The old time's reminders are now wrong: cancel the pending ones
    # and arm fresh ones for the new time.
    await cancel_pending_jobs(
        session, appt.id,
        kinds=("reminder_24h", "reminder_2h", "booking_confirmation"),
    )
    await _enqueue_appointment_jobs(session, clinic, appt)
    await _audit(session, auth, action="appointment.rescheduled",
                 resource_type="appointment", resource_id=str(appt.id),
                 details=f"moved to {appt.starts_at.isoformat() if appt.starts_at else None}")
    await session.commit()
    return _appointment_out(appt)


# ------------------------------------------------------------------- patients

class PatientCreateRequest(BaseModel):
    phone: str = Field(min_length=3, max_length=31)
    name: str | None = None
    notes: str | None = None
    # Desktop outbox replay key: a retried create carrying the same key
    # returns the already-created row (200) instead of a 409 / second
    # patient. The phone-unique 409 stays the guard for no-key callers.
    idempotency_key: str | None = Field(default=None, max_length=128)


@router.get("/patients")
async def list_patients(
    q: str | None = None, limit: int = 50, clinic_id: str | None = None,
    since: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    clinic = await _resolve_clinic(session, auth, clinic_id)
    since_dt = _parse_since(since)
    stmt = select(Patient).where(
        Patient.tenant_id == clinic.tenant_id, Patient.clinic_id == clinic.id,
    )
    if since_dt is not None:
        stmt = stmt.where(Patient.updated_at >= since_dt)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where((Patient.phone.like(like)) | (Patient.name.like(like)))
    rows = (await session.execute(
        stmt.order_by(Patient.created_at.desc()).limit(min(max(limit, 1), 200))
    )).scalars().all()
    return {"patients": [
        {"id": str(p.id), "clinic_id": str(p.clinic_id) if p.clinic_id else None,
         "phone": p.phone, "name": p.name, "visits": p.visits,
         "last_visit": _s(p.last_visit), "notes": p.notes,
         "created_at": _s(p.created_at)}
        for p in rows
    ]}


@router.get("/patients/{patient_id}")
async def get_patient(patient_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    pid = _parse_uuid(patient_id)
    row = (await session.execute(select(Patient).where(Patient.id == pid))).scalar_one_or_none() if pid else None
    if row is None or (not auth.is_admin and row.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="patient not found")
    return {"id": str(row.id), "clinic_id": str(row.clinic_id) if row.clinic_id else None,
            "phone": row.phone, "name": row.name, "visits": row.visits,
            "last_visit": _s(row.last_visit), "notes": row.notes,
            "created_at": _s(row.created_at)}


@router.post("/patients", status_code=201)
async def create_patient(
    body: PatientCreateRequest, response: Response, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    from sqlalchemy.exc import IntegrityError

    clinic = await _resolve_clinic(session, auth, clinic_id)
    # Idempotent retry: the same key already created this patient.
    if body.idempotency_key:
        existing = (await session.execute(
            select(Patient).where(
                Patient.tenant_id == clinic.tenant_id,
                Patient.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none()
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "phone": existing.phone,
                    "name": existing.name, "visits": existing.visits}
    existing = (await session.execute(
        select(Patient).where(Patient.tenant_id == clinic.tenant_id, Patient.phone == body.phone)
    )).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="patient with this phone already exists",
                            headers={"X-Existing-Id": str(existing.id)})
    row = Patient(tenant_id=clinic.tenant_id, clinic_id=clinic.id,
                  phone=body.phone, name=body.name, notes=body.notes,
                  idempotency_key=body.idempotency_key)
    # Same savepoint pattern as create_service: the partial unique
    # index on (tenant, idempotency_key) — or the phone unique — is the
    # backstop for a race past the lookups above.
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        existing = (await session.execute(
            select(Patient).where(
                Patient.tenant_id == clinic.tenant_id,
                Patient.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none() if body.idempotency_key else None
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "phone": existing.phone,
                    "name": existing.name, "visits": existing.visits}
        raise HTTPException(status_code=409, detail="patient with this phone already exists") from None
    await session.commit()
    return {"id": str(row.id), "phone": row.phone, "name": row.name, "visits": 0}


class PatientPatchRequest(BaseModel):
    phone: str | None = Field(default=None, min_length=3, max_length=31)
    name: str | None = None
    notes: str | None = None


@router.patch("/patients/{patient_id}")
async def update_patient(
    patient_id: str, body: PatientPatchRequest,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Desktop ``update_patient`` outbox replay (and dashboard edits):
    apply the fields the caller actually sent — ``model_fields_set``
    keeps an explicit ``null`` (clear the name/notes) distinct from an
    absent field. A phone change must stay unique inside the tenant
    (409, same as create). Any tenant member may edit — reception
    updates notes at the front desk — but never another tenant's row
    (404, same as ``GET /api/patients/{id}``). The response carries
    ``updated_at`` so the desktop ``upsert_patient`` can adopt the row
    and clear its pending flag."""
    pid = _parse_uuid(patient_id)
    row = (await session.execute(select(Patient).where(Patient.id == pid))).scalar_one_or_none() if pid else None
    if row is None or (not auth.is_admin and row.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="patient not found")
    if "phone" in body.model_fields_set and body.phone is not None and body.phone != row.phone:
        clash = (await session.execute(
            select(Patient).where(Patient.tenant_id == row.tenant_id, Patient.phone == body.phone)
        )).scalar_one_or_none()
        if clash is not None:
            raise HTTPException(status_code=409, detail="patient with this phone already exists",
                                headers={"X-Existing-Id": str(clash.id)})
    for key in ("phone", "name", "notes"):
        if key in body.model_fields_set:
            setattr(row, key, getattr(body, key))
    await _audit(session, auth, action="patient.updated",
                 resource_type="patient", resource_id=str(row.id))
    await session.commit()
    await session.refresh(row)
    return {"id": str(row.id), "clinic_id": str(row.clinic_id) if row.clinic_id else None,
            "phone": row.phone, "name": row.name, "visits": row.visits,
            "last_visit": _s(row.last_visit), "notes": row.notes,
            "created_at": _s(row.created_at), "updated_at": _s(row.updated_at)}


# ---------------------------------------------------------------------- staff

class StaffAssignRequest(BaseModel):
    email: str
    clinic_id: str
    staff_role: str = "reception"


@router.get("/staff")
async def list_staff(
    clinic_id: str | None = None, since: str | None = None, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``listStaff``: admin sees every membership; anyone else
    sees their own clinic's team. Rows are ``tenant_users`` + user email,
    rendered in the dashboard's Staff shape (``clinic_id`` is the clinic
    of the member's tenant). ``since`` (ISO-8601) is the desktop delta
    watermark: only memberships with ``updated_at`` at or after it are
    returned (role changes move ``updated_at``; removals surface as
    tombstones in ``GET /api/sync/delta``)."""
    since_dt = _parse_since(since)
    if auth.is_admin and clinic_id:
        clinic = await _resolve_clinic(session, auth, clinic_id)
        tenant_ids = [clinic.tenant_id]
    elif auth.is_admin:
        tenant_ids = [t for (t,) in (await session.execute(select(Tenant.id))).all()]
    else:
        tenant_ids = [auth.tenant_id]
    stmt = (
        select(TenantUser, User)
        .join(User, User.id == TenantUser.user_id)
        .where(TenantUser.tenant_id.in_(tenant_ids))
        .order_by(TenantUser.created_at.desc()).limit(200)
    )
    if since_dt is not None:
        stmt = stmt.where(TenantUser.updated_at >= since_dt)
    rows = (await session.execute(stmt)).all()
    clinics_by_tenant = {
        str(c.tenant_id): str(c.id)
        for c in (await session.execute(
            select(Clinic).where(Clinic.tenant_id.in_(tenant_ids)))).scalars().all()
    }
    return [
        {"id": str(tu.id), "user_id": str(u.id), "email": u.email,
         "name": u.full_name, "clinic_id": clinics_by_tenant.get(str(tu.tenant_id)),
         "staff_role": tu.role_code or "reception", "active": bool(u.is_active),
         "created_at": _s(tu.created_at)}
        for tu, u in rows
    ]


@router.post("/staff")
async def assign_staff(body: StaffAssignRequest, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Dashboard ``assignStaff`` (clinic owner or platform admin): link
    an already-registered user to a clinic with a role. Unknown email →
    404 (the user must register first — or be invited, see
    ``POST /api/invitations``); existing membership is updated, not
    duplicated. An owner may only link to their own clinic and only to
    ``manager`` / ``reception`` — never ``owner``, never platform admin
    (``is_admin`` is a DB flag no endpoint here touches)."""
    _require_owner_or_admin(auth)
    email = _normalize_email(body.email)
    if body.staff_role not in STAFF_ROLES:
        raise HTTPException(status_code=422, detail="staff_role must be manager or reception")
    clinic = await _resolve_clinic(session, auth, body.clinic_id)
    target = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="no registered account with this email — invite them first")
    existing = (await session.execute(
        select(TenantUser).where(TenantUser.tenant_id == clinic.tenant_id, TenantUser.user_id == target.id)
    )).scalar_one_or_none()
    if existing is not None and (existing.role_code or "") == "owner" and not auth.is_admin:
        raise HTTPException(
            status_code=403, detail="only a platform admin can change an owner's membership")
    if existing is not None:
        existing.role_code = body.staff_role
    else:
        session.add(TenantUser(tenant_id=clinic.tenant_id, user_id=target.id, role_code=body.staff_role))
    await _audit(session, auth, action="staff.assigned", resource_type="staff",
                 resource_id=email, details=f"{email} → {body.staff_role}")
    await session.commit()
    return {"ok": True}


@router.patch("/staff/{user_id}")
async def update_staff_role(
    user_id: str, body: dict, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Change a member's role (clinic owner or platform admin; a manager
    may not promote). An owner may only touch their own clinic's staff —
    never another owner and never themselves (see ``_guard_staff_target``)."""
    _require_owner_or_admin(auth)
    if body.get("staff_role") not in STAFF_ROLES:
        raise HTTPException(status_code=422, detail="staff_role must be manager or reception")
    uid = _parse_uuid(user_id)
    if uid is None:
        raise HTTPException(status_code=404, detail="staff member not found")
    stmt = select(TenantUser).where(TenantUser.user_id == uid)
    if clinic_id:
        clinic = await _resolve_clinic(session, auth, clinic_id)
        stmt = stmt.where(TenantUser.tenant_id == clinic.tenant_id)
    elif not auth.is_admin:
        # No clinic given: an owner is scoped to their own tenant only.
        stmt = stmt.where(TenantUser.tenant_id == auth.tenant_id)
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="staff member not found")
    _guard_staff_target(auth, row)
    await _audit(session, auth, action="staff.role_changed", resource_type="staff",
                 resource_id=str(uid), details=body["staff_role"])
    row.role_code = body["staff_role"]
    await session.commit()
    return {"ok": True, "user_id": str(uid), "staff_role": row.role_code}


@router.delete("/staff/{user_id}")
async def remove_staff(user_id: str, clinic_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Remove a membership (clinic owner or platform admin). The user
    account itself stays. An owner may only remove their own clinic's
    staff — never another owner and never themselves."""
    _require_owner_or_admin(auth)
    uid = _parse_uuid(user_id)
    clinic = await _resolve_clinic(session, auth, clinic_id)
    if uid is None:
        raise HTTPException(status_code=404, detail="staff member not found")
    row = (await session.execute(
        select(TenantUser).where(TenantUser.tenant_id == clinic.tenant_id, TenantUser.user_id == uid)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="staff member not found")
    _guard_staff_target(auth, row)
    await _audit(session, auth, action="staff.removed", resource_type="staff",
                 resource_id=str(uid))
    # Hard delete of the membership: leave a tombstone (keyed by the
    # membership id, the ``id`` in the GET /api/staff shape) so the
    # desktop delta sync learns the member left.
    await record_sync_deletion(session, clinic.tenant_id, "staff", row.id)
    await session.delete(row)
    await session.commit()
    return {"ok": True}


# ------------------------------------------------------------ invitations

INVITE_TTL_DAYS = 7


class InvitationCreateRequest(BaseModel):
    email: str
    staff_role: str = "reception"
    clinic_id: str | None = None


class InvitationAcceptRequest(BaseModel):
    token: str
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = None


def _invitation_out(inv: StaffInvitation, clinic_name: str | None = None) -> dict:
    expires = inv.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)  # SQLite returns naive
    if inv.accepted_at is not None:
        status = "accepted"
    elif expires is not None and expires <= datetime.now(UTC):
        status = "expired"
    else:
        status = "pending"
    return {
        "id": str(inv.id), "email": inv.email, "staff_role": inv.role_code,
        "clinic_id": str(inv.clinic_id), "clinic_name": clinic_name,
        "status": status, "expires_at": _s(inv.expires_at),
        "accepted_at": _s(inv.accepted_at), "created_at": _s(inv.created_at),
    }


async def _send_invitation_email(clinic: Clinic, email: str, token: str, role: str) -> bool:
    """Send the invitation email off the event loop (never raises).

    Returns False when the mailer is not configured (no SMTP_HOST or
    DASHBOARD_URL) or the send fails — the caller reports that
    plainly instead of pretending the email went out.
    """
    import anyio

    from app.core.mailer import mailer_configured, send_staff_invitation_email

    settings = get_settings()
    if not mailer_configured(settings):
        return False
    return await anyio.to_thread.run_sync(
        send_staff_invitation_email, settings, email, token, clinic.name, role
    )


def _invitation_result(
    inv: StaffInvitation, clinic: Clinic, token: str, email_sent: bool,
) -> dict:
    """The create/resend response: the invitation plus delivery truth.

    When the email did NOT go out, the response carries the invite
    link so the owner can share it by hand (WhatsApp, etc.) instead —
    the invitation is still valid; only the delivery failed. The link
    is never returned once the email was sent (the invitee has it).
    """
    out = _invitation_out(inv, clinic.name)
    out["email_sent"] = email_sent
    out["mailer_configured"] = bool(
        get_settings().smtp_host and get_settings().dashboard_url
    )
    if not email_sent:
        from app.core.mailer import build_invitation_link

        out["invite_url"] = build_invitation_link(get_settings().dashboard_url, token)
    return out


@router.get("/invitations")
async def list_invitations(
    clinic_id: str | None = None, since: str | None = None, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """List the clinic's invitations (owner or platform admin), newest
    first. ``status`` is computed: ``pending`` / ``accepted`` / ``expired``.
    ``since`` (ISO-8601) is the desktop delta watermark."""
    clinic = await _resolve_clinic(session, auth, clinic_id)
    since_dt = _parse_since(since)
    stmt = (
        select(StaffInvitation)
        .where(
            StaffInvitation.tenant_id == clinic.tenant_id,
            StaffInvitation.clinic_id == clinic.id,
        )
        .order_by(StaffInvitation.created_at.desc())
    )
    if since_dt is not None:
        stmt = stmt.where(StaffInvitation.updated_at >= since_dt)
    rows = (await session.execute(stmt)).scalars().all()
    return {"invitations": [_invitation_out(r, clinic.name) for r in rows]}


@router.post("/invitations", status_code=201)
async def create_invitation(
    body: InvitationCreateRequest, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Invite a staff member by email (clinic owner or platform admin).

    Creates (or refreshes) the invitation, then emails the invitee a
    link to ``/register?invite=<token>`` — when the mailer is
    configured (``SMTP_HOST`` + ``DASHBOARD_URL``). When it is not,
    the invitation is still created and the response carries
    ``email_sent: false`` + ``invite_url`` so the owner can share the
    link by hand. Re-inviting the same address refreshes the token
    (the old link stops working) instead of duplicating the row.
    Inviting someone who is already a member is a 409.
    """
    _require_owner_or_admin(auth)
    email = _normalize_email(body.email)
    if body.staff_role not in STAFF_ROLES:
        raise HTTPException(status_code=422, detail="staff_role must be manager or reception")
    clinic = await _resolve_clinic(session, auth, body.clinic_id)
    target = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if target is not None:
        member = (
            await session.execute(
                select(TenantUser).where(
                    TenantUser.tenant_id == clinic.tenant_id,
                    TenantUser.user_id == target.id,
                )
            )
        ).scalar_one_or_none()
        if member is not None:
            raise HTTPException(
                status_code=409, detail="this email is already a member of the clinic")
    token = create_invitation_token()
    expires = datetime.now(UTC) + timedelta(days=INVITE_TTL_DAYS)
    existing = (
        await session.execute(
            select(StaffInvitation).where(
                StaffInvitation.tenant_id == clinic.tenant_id,
                StaffInvitation.email == email,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.token_hash = hash_reset_token(token)
        existing.expires_at = expires
        existing.accepted_at = None
        existing.role_code = body.staff_role
        existing.invited_by_user_id = auth.user.id
        inv = existing
    else:
        inv = StaffInvitation(
            tenant_id=clinic.tenant_id, clinic_id=clinic.id, email=email,
            role_code=body.staff_role, token_hash=hash_reset_token(token),
            expires_at=expires, invited_by_user_id=auth.user.id,
        )
        session.add(inv)
    await session.flush()
    email_sent = await _send_invitation_email(clinic, email, token, body.staff_role)
    await _audit(session, auth, action="invitation.created", resource_type="invitation",
                 resource_id=str(inv.id),
                 details=f"{email} → {body.staff_role} · email_sent={email_sent}")
    await session.commit()
    return _invitation_result(inv, clinic, token, email_sent)


@router.post("/invitations/{invitation_id}/resend")
async def resend_invitation(
    invitation_id: str, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Refresh a pending invitation's token + expiry and re-send the
    email (owner or platform admin). The old link stops working."""
    _require_owner_or_admin(auth)
    iid = _parse_uuid(invitation_id)
    inv = (
        await session.execute(select(StaffInvitation).where(StaffInvitation.id == iid))
    ).scalar_one_or_none() if iid else None
    if inv is None or (not auth.is_admin and inv.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="invitation not found")
    if inv.accepted_at is not None:
        raise HTTPException(status_code=409, detail="invitation already accepted")
    clinic = (
        await session.execute(select(Clinic).where(Clinic.id == inv.clinic_id))
    ).scalar_one()
    token = create_invitation_token()
    inv.token_hash = hash_reset_token(token)
    inv.expires_at = datetime.now(UTC) + timedelta(days=INVITE_TTL_DAYS)
    await session.flush()
    email_sent = await _send_invitation_email(clinic, inv.email, token, inv.role_code)
    await _audit(session, auth, action="invitation.resent", resource_type="invitation",
                 resource_id=str(inv.id), details=f"email_sent={email_sent}")
    await session.commit()
    return _invitation_result(inv, clinic, token, email_sent)


@router.delete("/invitations/{invitation_id}")
async def revoke_invitation(
    invitation_id: str, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Revoke (delete) an invitation (owner or platform admin). The link
    stops working immediately; the invitee's account (if any) is untouched."""
    _require_owner_or_admin(auth)
    iid = _parse_uuid(invitation_id)
    inv = (
        await session.execute(select(StaffInvitation).where(StaffInvitation.id == iid))
    ).scalar_one_or_none() if iid else None
    if inv is None or (not auth.is_admin and inv.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="invitation not found")
    # Hard delete: leave a tombstone for the desktop delta sync.
    await record_sync_deletion(session, inv.tenant_id, "invitations", inv.id)
    await session.delete(inv)
    await _audit(session, auth, action="invitation.revoked", resource_type="invitation",
                 resource_id=str(inv.id), details=inv.email)
    await session.commit()
    return {"ok": True}


@router.get("/invitations/lookup")
async def lookup_invitation(
    token: str, session: AsyncSession = Depends(_get_session),
):
    """Public: what does this invite token open? (No auth — the token
    itself is the secret.) The register page calls this to show the
    clinic name and role before the invitee sets a password. Unknown
    token → 404; expired → 400; already accepted → 400."""
    inv = (
        await session.execute(
            select(StaffInvitation).where(
                StaffInvitation.token_hash == hash_reset_token(token))
        )
    ).scalar_one_or_none()
    if inv is None:
        raise HTTPException(status_code=404, detail="invitation not found")
    expires = inv.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)  # SQLite returns naive
    if inv.accepted_at is not None:
        raise HTTPException(status_code=400, detail="invitation already accepted")
    if expires is not None and expires <= datetime.now(UTC):
        raise HTTPException(status_code=400, detail="invitation expired — ask for a new one")
    clinic = (
        await session.execute(select(Clinic).where(Clinic.id == inv.clinic_id))
    ).scalar_one_or_none()
    return {
        "email": inv.email, "staff_role": inv.role_code,
        "clinic_id": str(inv.clinic_id),
        "clinic_name": clinic.name if clinic else None,
        "expires_at": _s(inv.expires_at),
    }


@router.post("/invitations/accept")
async def accept_invitation(
    body: InvitationAcceptRequest, session: AsyncSession = Depends(_get_session),
):
    """Accept an invitation (public): set a password and join the team.

    The invitation's email is fixed — the token decides who joins.
    If that email already has an account, the password must match it
    (the account is linked, not recreated); otherwise the account is
    created. Either way the caller leaves signed in (``access_token``)
    as a member of the clinic with the invited role (manager /
    reception — never owner, never platform admin). A used or expired
    token is a 400.
    """
    inv = (
        await session.execute(
            select(StaffInvitation).where(
                StaffInvitation.token_hash == hash_reset_token(body.token))
        )
    ).scalar_one_or_none()
    expires = inv.expires_at if inv else None
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)  # SQLite returns naive
    if inv is None:
        raise HTTPException(status_code=400, detail="invalid invitation")
    if inv.accepted_at is not None:
        raise HTTPException(status_code=400, detail="invitation already accepted")
    if expires is not None and expires <= datetime.now(UTC):
        raise HTTPException(status_code=400, detail="invitation expired — ask for a new one")
    user = (
        await session.execute(select(User).where(User.email == inv.email))
    ).scalar_one_or_none()
    if user is not None:
        if not user.is_active:
            raise HTTPException(status_code=403, detail="account is inactive")
        if not user.password_hash or not verify_password(body.password, user.password_hash):
            raise HTTPException(
                status_code=401,
                detail="this email already has an account — sign in with its password",
            )
    else:
        user = User(
            email=inv.email,
            full_name=(body.full_name or "").strip() or None,
            password_hash=hash_password(body.password),
            is_active=True, auth_version=0,
        )
        session.add(user)
        await session.flush()
    member = (
        await session.execute(
            select(TenantUser).where(
                TenantUser.tenant_id == inv.tenant_id,
                TenantUser.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if member is not None:
        raise HTTPException(
            status_code=409, detail="this email is already a member of the clinic")
    session.add(TenantUser(
        tenant_id=inv.tenant_id, user_id=user.id, role_code=inv.role_code))
    inv.accepted_at = datetime.now(UTC)
    await session.commit()
    token = _token_for(user, inv.tenant_id, inv.role_code)
    return {
        "access_token": token, "token_type": "bearer",
        "user": _user_out(user, inv.tenant_id, inv.role_code),
        "tenant_id": str(inv.tenant_id),
    }


# ----------------------------------------------------------- conversations

def _conversation_out(c: Conversation, customer: Customer | None) -> dict:
    paused = c.status == "waiting_human"
    return {
        "id": str(c.id), "clinic_id": None,
        "patient_phone": customer.phone if customer else None,
        "patient_name": customer.name if customer else None,
        "channel": c.channel, "status": c.status,
        "state": "handoff" if paused else ("closed" if c.status == "closed" else "active"),
        "bot_paused": paused, "unread_count": c.unread_count or 0,
        "last_message_at": _s(c.last_message_at),
        "assignee_user_id": _s(c.assignee_user_id),
        "created_at": _s(c.created_at), "updated_at": _s(c.updated_at),
    }


def _message_out(m: Message) -> dict:
    sender = {"customer": "patient", "agent": "staff", "ai": "bot"}.get(m.sender_type, m.sender_type)
    direction = "in" if m.direction == "inbound" else "out"
    return {
        "id": str(m.id), "conversation_id": str(m.conversation_id),
        "direction": direction, "sender": sender, "sender_type": m.sender_type,
        "body": m.body, "channel": m.channel, "status": m.status,
        "content_type": m.content_type, "media_url": m.media_url,
        "wa_message_id": (m.provider_metadata or {}).get("wamid") or m.channel_message_id,
        "created_at": _s(m.created_at), "updated_at": _s(m.updated_at),
        # Soft-delete flag (§155): a deleted message reads as a
        # placeholder in the inbox; the delta feed reports its id under
        # ``deleted`` instead of returning the row again.
        "deleted": bool(m.deleted),
    }


PREVIEW_MAX_CHARS = 120


async def _last_previews(
    session: AsyncSession, tenant_id: uuid.UUID,
    conversation_ids: list[uuid.UUID],
) -> dict[str, str]:
    """Latest message body per conversation (one query, newest first).

    The inbox list shows this as the conversation preview; a
    conversation with no messages has no preview (``None``). Bodies
    are truncated to ``PREVIEW_MAX_CHARS`` so a long message cannot
    blow up the list payload.
    """
    if not conversation_ids:
        return {}
    rows = (
        await session.execute(
            select(Message.conversation_id, Message.body, Message.created_at)
            .where(
                Message.tenant_id == tenant_id,
                Message.conversation_id.in_(conversation_ids),
            )
            .order_by(Message.created_at.desc())
        )
    ).all()
    previews: dict[str, str] = {}
    for conv_id, body, _created in rows:
        key = str(conv_id)
        if key in previews:
            continue
        text = (body or "").strip()
        if len(text) > PREVIEW_MAX_CHARS:
            text = text[:PREVIEW_MAX_CHARS].rstrip() + "…"
        previews[key] = text
    return previews


@router.get("/conversations")
async def list_conversations(
    channel: str | None = None, status: str | None = None, limit: int = 60,
    clinic_id: str | None = None, since: str | None = None, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``listConversations`` (newest first, 60). Patient phone /
    name come from the joined ``customers`` row — the inbox tables have
    no ``patient_phone`` column of their own. For the full inbox feature
    set (assign / close / read / reactions / SSE stream) use the reused
    inbox router (``/conversations…``) — see API-CONTRACT.md §Reused.
    ``since`` (ISO-8601) is the desktop delta watermark: only
    conversations with ``updated_at`` at or after it are returned
    (a new message moves the conversation's ``updated_at``)."""
    clinic = await _resolve_clinic(session, auth, clinic_id)
    since_dt = _parse_since(since)
    stmt = (
        select(Conversation, Customer)
        .join(Customer, Customer.id == Conversation.customer_id)
        .where(Conversation.tenant_id == clinic.tenant_id,
               Conversation.deleted_at.is_(None))
        .order_by(Conversation.last_message_at.desc().nullslast(),
                  Conversation.created_at.desc())
        .limit(min(max(limit, 1), 200))
    )
    if since_dt is not None:
        stmt = stmt.where(Conversation.updated_at >= since_dt)
    if channel:
        stmt = stmt.where(Conversation.channel == channel)
    if status:
        stmt = stmt.where(Conversation.status == status)
    rows = (await session.execute(stmt)).all()
    previews = await _last_previews(
        session, clinic.tenant_id, [conv.id for conv, _ in rows])
    out = []
    for conv, customer in rows:
        item = _conversation_out(conv, customer)
        item["last_preview"] = previews.get(str(conv.id))
        item["clinic_id"] = str(clinic.id)
        out.append(item)
    return {"conversations": out}


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    cid = _parse_uuid(conversation_id)
    conv = (await session.execute(select(Conversation).where(Conversation.id == cid))).scalar_one_or_none() if cid else None
    if conv is None or (not auth.is_admin and conv.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="conversation not found")
    customer = (await session.execute(select(Customer).where(Customer.id == conv.customer_id))).scalar_one_or_none()
    clinic = await _load_clinic(session, conv.tenant_id)
    item = _conversation_out(conv, customer)
    previews = await _last_previews(session, conv.tenant_id, [conv.id])
    item["last_preview"] = previews.get(str(conv.id))
    item["clinic_id"] = str(clinic.id) if clinic else None
    # Enforced-limit state for this thread (audit review-2 item 7c):
    # how many bot messages it sent today and whether it hit the cap.
    # Plus the customer's current marketing consent (7a) — the gate
    # the promotional door checks before sending.
    if clinic is not None:
        from app.modules.ai.agents.clinic.limits import bot_cap_state

        cap = await bot_cap_state(session, clinic, conv.id)
        item["bot_msgs_today"] = cap["sent_today"]
        item["bot_cap"] = cap["cap"]
        item["bot_cap_reached"] = cap["reached"]
    from app.core.consent import get_marketing_consent

    item["marketing_consent"] = await get_marketing_consent(
        session, conv.tenant_id, customer_id=conv.customer_id, channel=conv.channel
    )
    return item


@router.get("/conversations/{conversation_id}/messages")
async def get_thread(conversation_id: str, limit: int = 100, since: str | None = None, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Dashboard ``getThread``: last 100 messages, oldest first (P0-5).
    ``since`` (ISO-8601) narrows to messages created AFTER it — the
    thread view's watermark is creation time (delivery-status changes
    on older messages surface through ``GET /api/sync/delta``, which
    reads ``updated_at``)."""
    cid = _parse_uuid(conversation_id)
    conv = (await session.execute(select(Conversation).where(Conversation.id == cid))).scalar_one_or_none() if cid else None
    if conv is None or (not auth.is_admin and conv.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="conversation not found")
    since_dt = _parse_since(since)
    messages = await ConversationService.list_messages(
        session, conv.tenant_id, conv.id, limit=min(max(limit, 1), 200),
        after_created_at=since_dt)
    return {"messages": [_message_out(m) for m in messages]}


class StaffReplyRequest(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    # Desktop outbox replay key: a retried reply carrying the same key
    # returns the already-created message (200) instead of a second
    # message — and instead of re-running the 24h-window policy check,
    # which could refuse a replay whose window has since closed.
    idempotency_key: str | None = Field(default=None, max_length=128)


@router.post("/conversations/{conversation_id}/messages", status_code=201)
async def send_staff_reply(
    conversation_id: str, body: StaffReplyRequest, response: Response,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``sendStaffReply``: staff reply pauses the bot
    (``waiting_human``) and assigns the thread to the replier. The
    message is queued through the same ``add_message`` path as the
    inbox send endpoint, so channel-window policy applies: outside the
    24h window a plain-text reply is refused (403, template required)
    instead of silently never arriving. A retried call carrying the
    same ``idempotency_key`` returns the already-created message
    (200) instead of a second one — the lookup runs before the policy
    check, so a replay is not refused just because the window has
    since closed."""
    cid = _parse_uuid(conversation_id)
    conv = (await session.execute(select(Conversation).where(Conversation.id == cid))).scalar_one_or_none() if cid else None
    if conv is None or (not auth.is_admin and conv.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="conversation not found")
    text = body.body.strip()
    if not text:
        raise HTTPException(status_code=422, detail="message is empty")
    if body.idempotency_key:
        # Replay: the row is already there. (add_message looks the key
        # up again as the backstop for a race past this check.)
        message = (await session.execute(
            select(Message).where(
                Message.tenant_id == conv.tenant_id,
                Message.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none()
        if message is not None:
            response.status_code = 200
    else:
        message = None
    if message is None:
        try:
            message = await ConversationService.add_message(
                session, conv.tenant_id, conversation_id=conv.id,
                direction="outbound", sender_type="agent", body=text,
                sender_user_id=auth.user.id,
                idempotency_key=body.idempotency_key,
            )
        except OutboundBlockedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    await ConversationService.assign(
        session, conv.tenant_id, conv.id,
        assigned_to_user_id=auth.user.id, assigned_by_user_id=auth.user.id,
    )
    await ConversationService.set_status(session, conv.tenant_id, conv.id, "waiting_human")
    clinic = await _load_clinic(session, conv.tenant_id)
    if clinic is not None:
        await _audit(session, auth, action="staff.reply", resource_type="conversation",
                     resource_id=str(conv.id), details="bot_paused = true")
    await session.commit()
    return {"message": _message_out(message)}


class BotPausedRequest(BaseModel):
    paused: bool


@router.post("/conversations/{conversation_id}/bot-paused")
async def set_bot_paused(
    conversation_id: str, body: BotPausedRequest,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``setBotPaused``: pause → ``waiting_human`` (+ handover
    row, reason ``manual_pause``); resume → ``open``."""
    cid = _parse_uuid(conversation_id)
    conv = (await session.execute(select(Conversation).where(Conversation.id == cid))).scalar_one_or_none() if cid else None
    if conv is None or (not auth.is_admin and conv.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="conversation not found")
    if body.paused:
        from app.modules.ai.handover import request_human_takeover
        await request_human_takeover(
            session, conv.tenant_id, conversation_id=conv.id,
            reason="manual_pause", note="paused by staff from the dashboard",
        )
        await ConversationService.set_status(session, conv.tenant_id, conv.id, "waiting_human")
        action = "bot.paused"
    else:
        await ConversationService.set_status(session, conv.tenant_id, conv.id, "open")
        action = "bot.resumed"
    await _audit(session, auth, action=action, resource_type="conversation",
                 resource_id=str(conv.id))
    await session.commit()
    return {"id": str(conv.id), "bot_paused": body.paused, "status": conv.status}


class ConsentRecordRequest(BaseModel):
    """Record one marketing-consent event for the conversation's customer.

    ``status`` is ``opt_in`` or ``opt_out``; ``channel`` defaults to the
    conversation's channel (``null`` = every channel); ``source`` says
    where the record came from (default ``dashboard`` — staff recording
    what the patient asked for).
    """

    status: str = Field(pattern="^(opt_in|opt_out)$")
    channel: str | None = None
    purpose: str = "marketing"
    source: str = "dashboard"


@router.get("/handovers/unaccepted")
async def list_unaccepted_handovers_endpoint(
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Unaccepted handovers (P1-8): open handover rows nobody has
    accepted yet, oldest first, with the overdue flag (SLA 15 min).
    The dashboard inbox surfaces these so a thread is never left
    waiting silently for a human who never came."""
    from app.modules.ai.handover import (
        HANDOVER_ACCEPT_SLA_MINUTES,
        handover_is_overdue,
        list_unaccepted_handovers,
    )

    rows = await list_unaccepted_handovers(session, tenant_id=auth.tenant_id)
    return {
        "sla_minutes": HANDOVER_ACCEPT_SLA_MINUTES,
        "handovers": [
            {
                "id": str(h.id),
                "conversation_id": str(h.conversation_id),
                "reason": h.reason,
                "note": h.note,
                "status": h.status,
                "created_at": h.created_at.isoformat() if h.created_at else None,
                "overdue": handover_is_overdue(h),
            }
            for h in rows
        ],
    }


@router.post("/conversations/{conversation_id}/consent", status_code=201)
async def record_conversation_consent(
    conversation_id: str, body: ConsentRecordRequest,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Record marketing consent for the conversation's customer (7a).

    The operational door for the consent store: staff record an opt-out
    the moment a patient asks to stop receiving offers, and the
    promotional gate honors it immediately on the next send. Returns
    the customer's current consent afterwards.
    """
    from app.core.consent import get_marketing_consent, record_consent

    cid = _parse_uuid(conversation_id)
    conv = (await session.execute(select(Conversation).where(Conversation.id == cid))).scalar_one_or_none() if cid else None
    if conv is None or (not auth.is_admin and conv.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="conversation not found")
    await record_consent(
        session, conv.tenant_id, customer_id=conv.customer_id,
        status=body.status, channel=body.channel or conv.channel,
        purpose=body.purpose, source=body.source,
    )
    await _audit(session, auth, action=f"consent.{body.status}",
                 resource_type="conversation", resource_id=str(conv.id),
                 details=f"marketing consent {body.status} on {body.channel or conv.channel}")
    await session.commit()
    return {
        "conversation_id": str(conv.id),
        "customer_id": str(conv.customer_id),
        "marketing_consent": await get_marketing_consent(
            session, conv.tenant_id, customer_id=conv.customer_id, channel=conv.channel
        ),
    }


# ---------------------------------------------------------------- agent config

@router.get("/agent/config")
async def get_agent_config(clinic_id: str | None = None, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Agent settings page: persona + limits + FAQ + today's spend.

    Also reports the clinic's effective model (``model`` + ``model_source``)
    and the curated ``model_options`` the dashboard picker may offer —
    every option id was verified on the Vercel AI Gateway model list.
    The dialect is NOT settable here: it follows the clinic's country
    (``country`` + ``country_options`` below) — see countries.py.

    The daily limits are enforced, not just displayed (audit review-2
    item 7): ``llm_budget_exceeded`` is True once today's spend hits
    the budget (further turns hand over with no reply), and
    ``bot_message_cap`` reports how many conversations hit the daily
    bot-message cap today.
    """
    from app.modules.ai.agents.clinic.countries import COUNTRY_OPTIONS
    from app.modules.ai.agents.clinic.limits import (
        conversations_at_bot_cap_today,
        llm_budget_state,
        max_bot_msgs_per_conversation_per_day,
    )
    from app.modules.ai.agents.clinic.llm import MODEL_OPTIONS
    from app.modules.ai.agents.clinic.llm_keys import effective_llm_model

    clinic = await _resolve_clinic(session, auth, clinic_id)
    today = _today_str(clinic.timezone)
    spend = (
        await session.execute(
            select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(
                LlmUsage.tenant_id == clinic.tenant_id,
                LlmUsage.clinic_id == clinic.id, LlmUsage.date == today,
            )
        )
    ).scalar_one()
    limits = clinic.limits or {}
    budget_state = await llm_budget_state(session, clinic, today)
    model, model_source = await effective_llm_model(session, clinic.tenant_id)
    return {
        "clinic_id": str(clinic.id),
        "agent_persona": clinic.persona_prompt, "persona_prompt": clinic.persona_prompt,
        "greeting": clinic.greeting, "dialect": clinic.dialect,
        "country": clinic.country,
        "country_options": [dict(option) for option in COUNTRY_OPTIONS],
        "response_language": clinic.response_language,
        "show_prices": clinic.show_prices, "handoff_enabled": clinic.handoff_enabled,
        "model": model, "model_source": model_source,
        "model_options": [dict(option) for option in MODEL_OPTIONS],
        "limits": {
            "max_bot_msgs_per_conversation_per_day": limits.get("max_bot_msgs_per_conversation_per_day", 40),
            "llm_daily_budget_usd": limits.get("llm_daily_budget_usd", 3),
        },
        "spend_today_usd": float(spend or 0),
        "llm_budget_usd": budget_state["budget_usd"],
        "llm_budget_exceeded": budget_state["exceeded"],
        "bot_message_cap": {
            "max_per_conversation_per_day": max_bot_msgs_per_conversation_per_day(clinic),
            "conversations_at_cap_today": await conversations_at_bot_cap_today(session, clinic, today),
        },
        "faq": await _faq_items(session, clinic),
    }


@router.patch("/agent/config")
async def update_agent_config(
    body: dict, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Agent settings save (manager+). Accepts ``agent_persona`` (dashboard
    name) or ``persona_prompt``; ``faq`` replaces the FAQ knowledge items.
    ``model`` switches the clinic's model (must be one of the verified
    ``MODEL_OPTIONS`` ids; null/empty clears back to the platform
    default) — unknown ids are 422, so a typo can never silently break
    the clinic's turns. ``dialect`` is NOT accepted here anymore: the
    dialect follows the clinic's country (PATCH /clinics/{id} with
    ``country``) — a ``dialect`` key in the body is ignored."""
    from app.modules.ai.agents.clinic.llm import ALLOWED_MODEL_IDS

    _require_manage(auth)
    clinic = await _resolve_clinic(session, auth, clinic_id)
    if "agent_persona" in body:
        clinic.persona_prompt = body["agent_persona"]
    if "persona_prompt" in body:
        clinic.persona_prompt = body["persona_prompt"]
    if "model" in body:
        raw = body["model"]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            clinic.llm_model = None
        elif isinstance(raw, str) and raw.strip() in ALLOWED_MODEL_IDS:
            clinic.llm_model = raw.strip()
        else:
            raise HTTPException(status_code=422, detail="unknown model id")
    for key in ("greeting", "response_language", "show_prices", "handoff_enabled"):
        if key in body:
            setattr(clinic, key, body[key])
    if isinstance(body.get("limits"), dict):
        merged = dict(clinic.limits or {})
        merged.update(body["limits"])
        clinic.limits = merged
    if "faq" in body:
        await session.execute(
            sa_delete(ClinicKnowledgeItem).where(
                ClinicKnowledgeItem.tenant_id == clinic.tenant_id,
                ClinicKnowledgeItem.clinic_id == clinic.id,
                ClinicKnowledgeItem.source_type == "faq",
            )
        )
        for item in body.get("faq") or []:
            if not isinstance(item, dict) or not str(item.get("q") or "").strip():
                continue
            session.add(ClinicKnowledgeItem(
                tenant_id=clinic.tenant_id, clinic_id=clinic.id,
                title=str(item["q"]).strip(), content=str(item.get("a") or ""),
                source_type="faq", visibility="customer_facing",
            ))
    await _audit(session, auth, action="agent.config_updated", resource_type="clinic",
                 resource_id=str(clinic.id))
    await session.commit()
    return await get_agent_config(clinic_id=str(clinic.id), auth=auth, session=session)


class SimulateRequest(BaseModel):
    phone: str = "+966500000000"
    name: str | None = "مريض تجريبي"
    text: str = Field(min_length=1, max_length=4000)
    clinic_id: str | None = None


# ------------------------------------------------------- LLM key (settings)

class LlmKeyRequest(BaseModel):
    api_key: str = Field(min_length=1, max_length=512)
    clinic_id: str | None = None


@router.put("/settings/llm-key")
async def set_llm_key(
    body: LlmKeyRequest, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Set (or replace) the clinic's own LLM API key (manager+).

    The settings page's paste-and-save field. The key is stored
    ENCRYPTED (``llm_keys`` — derived from ``AUTH_SECRET``), never in
    plaintext, and is never returned by any endpoint: the response
    carries only the masked hint (``••••`` + last 4 chars). The agent
    uses this key for the clinic's turns, falling back to the
    ``LLM_API_KEY`` env var when none is stored.
    """
    from app.modules.ai.agents.clinic.llm_keys import mask_hint, set_clinic_llm_key

    _require_manage(auth)
    clinic = await _resolve_clinic(session, auth, body.clinic_id)
    key = body.api_key.strip()
    if not key:
        raise HTTPException(status_code=422, detail="api_key must not be empty")
    row = await set_clinic_llm_key(session, auth.tenant_id, clinic.id, key)
    await _audit(session, auth, action="llm_key.set", resource_type="clinic",
                 resource_id=str(clinic.id), details="LLM key set")
    await session.commit()
    return {
        "clinic_id": str(clinic.id), "configured": True, "source": "clinic",
        "hint": mask_hint(key), "updated_at": _s(row.updated_at),
    }


@router.get("/settings/llm-key/status")
async def get_llm_key_status(
    clinic_id: str | None = None, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Whether an LLM key is configured for the clinic — and nothing else.

    ``configured`` is True when the clinic has a stored key OR the env
    ``LLM_API_KEY`` is set (the agent's fallback). ``hint`` is the
    masked ``••••`` + last 4 chars of the STORED key only (``null`` when
    the effective key comes from the environment — the server never
    exposes env secrets). ``source`` is ``clinic`` | ``environment`` |
    ``none``. The full key is never in any response.
    """
    clinic = await _resolve_clinic(session, auth, clinic_id)
    row = (
        await session.execute(
            select(ClinicLlmKey).where(ClinicLlmKey.tenant_id == clinic.tenant_id)
        )
    ).scalar_one_or_none()
    if row is not None:
        return {
            "clinic_id": str(clinic.id), "configured": True, "source": "clinic",
            "hint": row.key_hint, "updated_at": _s(row.updated_at),
        }
    if get_settings().llm_api_key:
        return {
            "clinic_id": str(clinic.id), "configured": True, "source": "environment",
            "hint": None, "updated_at": None,
        }
    return {
        "clinic_id": str(clinic.id), "configured": False, "source": "none",
        "hint": None, "updated_at": None,
    }


@router.delete("/settings/llm-key")
async def delete_llm_key(
    clinic_id: str | None = None, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Clear the clinic's stored LLM key (manager+). The agent falls
    back to the ``LLM_API_KEY`` env var afterwards (or 503s with no LLM
    when that is unset too)."""
    from app.modules.ai.agents.clinic.llm_keys import clear_clinic_llm_key

    _require_manage(auth)
    clinic = await _resolve_clinic(session, auth, clinic_id)
    await clear_clinic_llm_key(session, auth.tenant_id)
    await _audit(session, auth, action="llm_key.cleared", resource_type="clinic",
                 resource_id=str(clinic.id), details="LLM key cleared")
    await session.commit()
    return {"ok": True, "configured": False}


@router.post("/agent/simulate")
async def simulate_message(
    body: SimulateRequest, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``simulateMessage``: run one clinic-agent turn on the
    ``simulator`` channel and persist the inbound + reply messages.
    No LLM configured → 503 (never a fake reply). A paused thread
    (``waiting_human``) answers ``{paused: true}`` without running the agent.
    Usage is recorded in ``llm_usage`` (estimated cost) for the reports."""
    from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
    from app.modules.ai.handover import request_human_takeover

    clinic = await _resolve_clinic(session, auth, body.clinic_id)
    phone = body.phone.strip()
    customer = await CustomerService.get_or_create_by_identity(
        session, clinic.tenant_id, channel="simulator",
        external_id=phone, name=body.name,
    )
    conversation = await ConversationService.get_or_create(
        session, clinic.tenant_id, customer_id=customer.id, channel="simulator",
    )
    await ConversationService.add_message(
        session, clinic.tenant_id, conversation_id=conversation.id,
        direction="inbound", sender_type="customer", body=body.text.strip(),
    )
    await session.flush()
    if conversation.status == "waiting_human":
        await session.commit()
        # Paused thread: no canned reply — the dashboard shows the paused
        # state from `paused: true`; the patient hears nothing from the
        # agent until a human hands the thread back.
        return {"paused": True, "conversationId": str(conversation.id),
                "reply": None}
    agent_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"clinic-agent:{clinic.tenant_id}")
    outcome = await run_clinic_turn(
        session,
        TurnInput(
            tenant_id=clinic.tenant_id, conversation_id=conversation.id,
            agent_id=agent_id, patient_phone=phone, patient_name=body.name,
            body=body.text.strip(), channel="simulator",
            clinic_timezone=clinic.timezone,
        ),
    )
    if outcome.blocked_reason == "model_not_configured":
        await session.rollback()
        raise HTTPException(
            status_code=503,
            detail="no LLM model client configured — set LLM_BASE_URL, LLM_API_KEY and LLM_MODEL",
        )
    handed_over = False
    if outcome.handover_reason is not None:
        reason = outcome.handover_reason
        if reason == "policy":
            reason = "complex_problem"
        await request_human_takeover(
            session, clinic.tenant_id, conversation_id=conversation.id,
            reason=reason, note=outcome.handover_note,
        )
        await ConversationService.set_status(
            session, clinic.tenant_id, conversation.id, "waiting_human")
        handed_over = True
    if outcome.reply:
        try:
            await ConversationService.add_message(
                session, clinic.tenant_id, conversation_id=conversation.id,
                direction="outbound", sender_type="ai", body=outcome.reply,
            )
        except OutboundBlockedError:
            pass  # guardrail refusal: the turn result is still returned
    if outcome.tokens_in or outcome.tokens_out:
        from app.modules.ai.agents.clinic.llm_keys import effective_llm_model

        _model, _source = await effective_llm_model(session, clinic.tenant_id)
        session.add(LlmUsage(
            tenant_id=clinic.tenant_id, clinic_id=clinic.id,
            date=_today_str(clinic.timezone), purpose="simulator",
            model=_model or "automatic", tokens_in=outcome.tokens_in,
            tokens_out=outcome.tokens_out,
            cost_usd=round((outcome.tokens_in + outcome.tokens_out) * 0.0000006, 6),
        ))
    await session.commit()
    messages = await ConversationService.list_messages(
        session, clinic.tenant_id, conversation.id, limit=100)
    return {
        "paused": False, "conversationId": str(conversation.id),
        "reply": outcome.reply, "handoff": handed_over,
        "handoff_reason": outcome.handover_reason,
        "grounding": outcome.grounding,
        "toolCalls": [{"name": c.get("name"), "status": c.get("status")}
                      for c in outcome.tool_calls_made],
        "tokens_in": outcome.tokens_in, "tokens_out": outcome.tokens_out,
        "messages": [_message_out(m) for m in messages],
    }


# ------------------------------------------------------- Clinic Assistant

class AssistantHistoryItem(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class AssistantChatRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    history: list[AssistantHistoryItem] = Field(default_factory=list, max_length=8)
    clinic_id: str | None = None


@router.post("/assistant/chat")
async def assistant_chat(
    body: AssistantChatRequest, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Dashboard Clinic Assistant: one staff turn, read-only, stateless.

    The assistant answers the clinic's own staff from the clinic's own
    records (services/prices, doctors/hours, appointments, patients,
    inbox, reports). It is SEPARATE from the patient agent (Noor) and
    never books, cancels, reschedules, sends messages, or changes
    settings. History is client-held (last ≤8 turns); the backend
    persists no assistant chat rows — audit trail is ``llm_usage``
    with ``purpose="assistant"``. No LLM configured → 503 (never a fake
    reply). A medical question → ``reply: null`` +
    ``blocked_reason: "medical_refusal"``. A grounding failure after
    one regen → ``blocked_reason: "grounding_failed"``; a model failure
    → ``blocked_reason: "model_error"``.
    """
    from app.modules.ai.agents.clinic.assistant.medical import classify_staff_medical
    from app.modules.ai.agents.clinic.assistant.runner import AssistantRunner
    from app.modules.ai.agents.clinic.assistant.tools import StaffContext
    from app.modules.ai.agents.clinic.llm import ModelNotConfigured, NullModelClient
    from app.modules.ai.agents.clinic.llm_keys import (
        effective_llm_model,
        model_client_for_tenant,
    )

    clinic = await _resolve_clinic(session, auth, body.clinic_id)
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="text must not be empty")
    tier = classify_staff_medical(text)
    if tier in ("emergency", "medical"):
        # Possibly-clinical proceeds: service information is legitimate
        # clinic data, not medical advice; the model answers only from
        # the clinic's own service records.
        return {
            "reply": None, "blocked_reason": "medical_refusal",
            "toolCalls": [], "tokens_in": 0, "tokens_out": 0,
        }
    client = await model_client_for_tenant(session, clinic.tenant_id)
    # The loud null client means no LLM is configured for this tenant.
    # (A client without a ``configured`` flag — e.g. a test fake — is
    # treated as configured; the runner raises ModelNotConfigured for a
    # genuinely unconfigured client and that maps to 503 below.)
    if isinstance(client, NullModelClient) or not getattr(client, "configured", True):
        raise HTTPException(
            status_code=503,
            detail="no LLM model client configured — set LLM_BASE_URL, LLM_API_KEY and LLM_MODEL",
        )
    ctx = StaffContext(
        session=session, tenant_id=clinic.tenant_id, clinic=clinic,
        user_id=auth.user.id, role=auth.role_code,
    )
    runner = AssistantRunner(client=client)
    try:
        result = await runner.run(
            ctx,
            user_message=text,
            history=[
                {"role": item.role, "content": item.content}
                for item in body.history
            ],
        )
    except ModelNotConfigured:
        raise HTTPException(
            status_code=503,
            detail="no LLM model client configured — set LLM_BASE_URL, LLM_API_KEY and LLM_MODEL",
        ) from None
    if result.tokens_in or result.tokens_out:
        _model, _source = await effective_llm_model(session, clinic.tenant_id)
        session.add(LlmUsage(
            tenant_id=clinic.tenant_id, clinic_id=clinic.id,
            date=_today_str(clinic.timezone), purpose="assistant",
            model=_model or "automatic", tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
            cost_usd=round((result.tokens_in + result.tokens_out) * 0.0000006, 6),
        ))
    await session.commit()
    return {
        "reply": result.content,
        "blocked_reason": result.blocked_reason,
        "toolCalls": [{"name": c.get("name"), "status": c.get("status")}
                      for c in result.tool_calls_made],
        "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
    }


# -------------------------------------------------------------- reports/jobs

@router.get("/reports")
async def get_reports(
    date: str | None = None, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``getReports`` + bookings-by-day. ``date`` selects the
    spend day (default: the clinic's today)."""
    clinic = await _resolve_clinic(session, auth, clinic_id)
    day = date or _today_str(clinic.timezone)
    status_rows = (await session.execute(
        select(Appointment.status, func.count()).where(
            Appointment.tenant_id == clinic.tenant_id,
            Appointment.clinic_id == clinic.id,
        ).group_by(Appointment.status)
    )).all()
    counts = {s: int(n) for s, n in status_rows}
    total = sum(counts.values())
    source_rows = (await session.execute(
        select(Appointment.source, func.count()).where(
            Appointment.tenant_id == clinic.tenant_id,
            Appointment.clinic_id == clinic.id,
        ).group_by(Appointment.source)
    )).all()
    sources = {s or "unknown": int(n) for s, n in source_rows}
    from_bot = sources.get("bot", 0) + sources.get("agent", 0)
    conversations = (await session.execute(
        select(func.count()).select_from(Conversation).where(
            Conversation.tenant_id == clinic.tenant_id)
    )).scalar_one()
    messages = (await session.execute(
        select(func.count()).select_from(Message).where(
            Message.tenant_id == clinic.tenant_id)
    )).scalar_one()
    handoffs = (await session.execute(
        select(func.count()).select_from(Conversation).where(
            Conversation.tenant_id == clinic.tenant_id,
            Conversation.status == "waiting_human")
    )).scalar_one()
    spend = (await session.execute(
        select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(
            LlmUsage.tenant_id == clinic.tenant_id,
            LlmUsage.clinic_id == clinic.id, LlmUsage.date == day,
        )
    )).scalar_one()
    limits = clinic.limits or {}
    budget = float(limits.get("llm_daily_budget_usd") or 3)
    # Enforced-limit state (audit review-2 item 7): whether today's
    # spend already hit the budget, and how many conversations hit the
    # daily bot-message cap — the same numbers the agent enforces on.
    from app.modules.ai.agents.clinic.limits import conversations_at_bot_cap_today

    budget_exceeded = float(spend or 0) >= budget
    conversations_at_cap = await conversations_at_bot_cap_today(session, clinic, day)
    # Bookings by day, last 14 days (clinic-timezone dates).
    since = datetime.now(ZoneInfo(clinic.timezone or "Asia/Riyadh")) - timedelta(days=13)
    starts = (await session.execute(
        select(Appointment.starts_at).where(
            Appointment.tenant_id == clinic.tenant_id,
            Appointment.clinic_id == clinic.id,
            Appointment.starts_at.is_not(None),
            Appointment.starts_at >= since.astimezone(UTC),
        )
    )).scalars().all()
    by_day: dict[str, int] = {}
    tz = ZoneInfo(clinic.timezone or "Asia/Riyadh")
    for s in starts:
        key = (s if s.tzinfo else s.replace(tzinfo=UTC)).astimezone(tz).date().isoformat()
        by_day[key] = by_day.get(key, 0) + 1
    jobs = (await session.execute(
        select(ClinicAgentJob).where(
            ClinicAgentJob.tenant_id == clinic.tenant_id,
            ClinicAgentJob.clinic_id == clinic.id,
        ).order_by(ClinicAgentJob.created_at.desc()).limit(25)
    )).scalars().all()
    no_show = counts.get("no_show", 0)
    return {
        "clinic": {"name": clinic.name, "modules": clinic.modules or []},
        "date": day,
        "totals": {
            "appointments": total, "confirmed": counts.get("confirmed", 0),
            "requested": counts.get("requested", 0),
            "cancelled": counts.get("cancelled", 0),
            "completed": counts.get("completed", 0), "noShow": no_show,
            "fromBot": from_bot,
            "noShowRate": round((no_show / total) * 100) if total else 0,
            "botShare": round((from_bot / total) * 100) if total else 0,
            "conversations": int(conversations), "messages": int(messages),
            "handoffs": int(handoffs),
            "spendToday": round(float(spend or 0), 4), "budget": budget,
            "budgetExceeded": budget_exceeded,
            "conversationsAtBotCap": conversations_at_cap,
        },
        "byStatus": [{"status": s, "value": counts.get(s, 0)}
                     for s in ("requested", "confirmed", "completed", "cancelled", "no_show")],
        "bySource": [{"source": s, "value": sources.get(s, 0)}
                     for s in ("bot", "staff", "form")],
        "bookingsByDay": [{"date": d, "value": by_day.get(d, 0)}
                          for d in sorted(by_day)],
        "jobs": [_job_out(j) for j in jobs],
        "modules": clinic.modules or [],
    }


@router.get("/reports/platform")
async def get_platform_stats(auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    """Dashboard ``getPlatformStats`` (admin only)."""
    _require_admin(auth)
    today = _today_str("Asia/Riyadh")
    clinics = (await session.execute(
        select(Clinic).order_by(Clinic.created_at.desc()).limit(50))).scalars().all()
    spend = (await session.execute(
        select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(LlmUsage.date == today)
    )).scalar_one()
    audit_logs = (await session.execute(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(25))).scalars().all()
    webhook_events = (await session.execute(
        select(WebhookEvent).order_by(WebhookEvent.created_at.desc()).limit(20))).scalars().all()
    pending_jobs = (await session.execute(
        select(func.count()).select_from(ClinicAgentJob).where(ClinicAgentJob.status == "pending")
    )).scalar_one()
    per_clinic = []
    for clinic in clinics[:12]:
        convs = (await session.execute(
            select(func.count()).select_from(Conversation).where(
                Conversation.tenant_id == clinic.tenant_id))).scalar_one()
        appts = (await session.execute(
            select(func.count()).select_from(Appointment).where(
                Appointment.tenant_id == clinic.tenant_id))).scalar_one()
        per_clinic.append({
            "id": str(clinic.id), "name": clinic.name, "plan": clinic.plan,
            "modules": len(clinic.modules or []), "conversations": int(convs),
            "appointments": int(appts), "adapter": clinic.storage_adapter,
            "status": clinic.status, "size": clinic.size,
            "specialty": clinic.specialty,
        })
    return {
        "clinics": per_clinic,
        "totals": {
            "clinics": len(clinics), "spendToday": round(float(spend or 0), 4),
            "pendingJobs": int(pending_jobs),
            "conversations": sum(c["conversations"] for c in per_clinic),
            "appointments": sum(c["appointments"] for c in per_clinic),
        },
        "auditLogs": [_audit_out(a) for a in audit_logs],
        "webhookEvents": [_webhook_event_out(w) for w in webhook_events],
    }


def _audit_out(a: AuditLog) -> dict:
    return {"id": str(a.id), "actor_user_id": _s(a.actor_user_id),
            "action": a.action, "resource_type": a.resource_type,
            "resource_id": a.resource_id, "details": a.details,
            "created_at": _s(a.created_at)}


def _webhook_event_out(w: WebhookEvent) -> dict:
    payload = w.payload or {}
    preview = ""
    try:
        preview = str(payload)[:120]
    except Exception:
        preview = ""
    return {"id": str(w.id), "provider": w.provider,
            "event_type": w.event_type, "status": w.processing_status,
            "attempts": w.attempts, "preview": preview,
            "created_at": _s(w.created_at)}


@router.get("/audit-logs")
async def list_audit_logs(
    limit: int = 40, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``listAuditLogs`` (own clinic; admin may pass clinic_id)."""
    clinic = await _resolve_clinic(session, auth, clinic_id)
    rows = (await session.execute(
        select(AuditLog).where(AuditLog.tenant_id == clinic.tenant_id)
        .order_by(AuditLog.created_at.desc()).limit(min(max(limit, 1), 100))
    )).scalars().all()
    out = []
    for a in rows:
        item = _audit_out(a)
        item["clinic_id"] = str(clinic.id)
        item["target"] = a.resource_id
        out.append(item)
    return {"logs": out}


@router.get("/webhook-events")
async def list_webhook_events(
    limit: int = 20, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    clinic = await _resolve_clinic(session, auth, clinic_id)
    rows = (await session.execute(
        select(WebhookEvent).where(WebhookEvent.tenant_id == clinic.tenant_id)
        .order_by(WebhookEvent.created_at.desc()).limit(min(max(limit, 1), 100))
    )).scalars().all()
    return {"events": [_webhook_event_out(w) for w in rows]}


@router.get("/llm-usage")
async def list_llm_usage(
    date: str | None = None, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    clinic = await _resolve_clinic(session, auth, clinic_id)
    day = date or _today_str(clinic.timezone)
    rows = (await session.execute(
        select(LlmUsage).where(
            LlmUsage.tenant_id == clinic.tenant_id,
            LlmUsage.clinic_id == clinic.id, LlmUsage.date == day,
        ).order_by(LlmUsage.created_at.desc()).limit(200)
    )).scalars().all()
    return {"date": day, "usage": [
        {"id": str(r.id), "purpose": r.purpose, "model": r.model,
         "tokens_in": r.tokens_in, "tokens_out": r.tokens_out,
         "cost_usd": _s(r.cost_usd), "created_at": _s(r.created_at)}
        for r in rows
    ]}


# ------------------------------------------------------- agent traces (viewer)
# Staff-only, tenant-scoped: traces hold patient messages and phone
# numbers, so they are never public. ``get_current_auth`` requires a
# dashboard Bearer <redacted> (anonymous → 401); every query filters on the
# caller's tenant, and a foreign trace id answers 404 (never 403 —
# the existence of another clinic's trace must not leak). The list
# masks the patient phone (last 4 digits); the full phone is returned
# only on the single-trace read, where staff need it to match the
# conversation. Traces are append-only: there is no update or delete
# endpoint (retention purge is a scheduled job, see trace.py).

def _trace_list_out(row: AgentTrace) -> dict:
    decisions = row.decisions or {}
    return {
        "id": str(row.id),
        "conversation_id": str(row.conversation_id) if row.conversation_id else None,
        "patient_phone": mask_phone(row.patient_phone),
        "patient_name": row.patient_name,
        "channel": row.channel,
        "model": row.model,
        "tokens_in": row.tokens_in,
        "tokens_out": row.tokens_out,
        "outcome": row.outcome,
        "grounding": decisions.get("grounding"),
        "verifier": decisions.get("verifier"),
        "handover": (decisions.get("handover") or {}).get("reason"),
        "blocked_reason": decisions.get("blocked_reason"),
        "tool_call_count": len(row.tool_calls or []),
        "duration_s": (row.timings or {}).get("total_s"),
        "total_latency_ms": row.total_latency_ms,
        "budget_status": row.budget_status,
        "created_at": _s(row.created_at),
    }


def _trace_detail_out(row: AgentTrace) -> dict:
    out = _trace_list_out(row)
    out["patient_phone"] = row.patient_phone
    out["transcript"] = row.transcript or []
    out["tool_calls"] = row.tool_calls or []
    out["decisions"] = row.decisions or {}
    out["timings"] = row.timings or {}
    out["latency_breakdown"] = row.latency_breakdown or {}
    out["reasoning"] = row.reasoning
    out["reply"] = row.reply
    return out


@router.get("/agent/traces")
async def list_agent_traces(
    limit: int = 25, offset: int = 0, conversation_id: str | None = None,
    outcome: str | None = None, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Agent-thinking viewer: newest traces for this clinic, paginated.

    ``limit`` is clamped to 1–50, ``offset`` to ≥ 0. Filter by
    ``conversation_id`` (one thread's turns) or ``outcome``
    (replied / withheld / handed_over / empty / no_model). The list
    carries no transcript — fetch one trace for the full record.
    """
    clinic = await _resolve_clinic(session, auth, clinic_id)
    stmt = select(AgentTrace).where(
        AgentTrace.tenant_id == clinic.tenant_id,
        AgentTrace.clinic_id == clinic.id,
    ).order_by(AgentTrace.created_at.desc(), AgentTrace.id.desc())
    if conversation_id:
        wanted = _parse_uuid(conversation_id)
        if wanted is None:
            raise HTTPException(status_code=422, detail="conversation_id must be a UUID")
        stmt = stmt.where(AgentTrace.conversation_id == wanted)
    if outcome:
        if outcome not in ("replied", "withheld", "handed_over", "empty", "no_model"):
            raise HTTPException(status_code=422, detail="unknown outcome")
        stmt = stmt.where(AgentTrace.outcome == outcome)
    total = (await session.execute(
        select(func.count()).select_from(stmt.subquery())
    )).scalar_one()
    rows = (await session.execute(
        stmt.offset(max(offset, 0)).limit(min(max(limit, 1), 50))
    )).scalars().all()
    return {"traces": [_trace_list_out(r) for r in rows],
            "total": total, "limit": min(max(limit, 1), 50),
            "offset": max(offset, 0)}


@router.get("/agent/traces/{trace_id}")
async def get_agent_trace(
    trace_id: str, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """One turn's full trace: transcript, tool calls, decisions, timings.

    404 when the id is not a UUID, when there is no such trace, and
    when the trace belongs to another tenant — all three look the
    same from outside.
    """
    clinic = await _resolve_clinic(session, auth, clinic_id)
    wanted = _parse_uuid(trace_id)
    if wanted is None:
        raise HTTPException(status_code=404, detail="trace not found")
    row = (await session.execute(
        select(AgentTrace).where(
            AgentTrace.id == wanted,
            AgentTrace.tenant_id == clinic.tenant_id,
            AgentTrace.clinic_id == clinic.id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="trace not found")
    return {"trace": _trace_detail_out(row)}


# ---------------------------------------------------------------------- jobs

@router.get("/jobs")
async def list_jobs(
    status: str | None = None, limit: int = 25, clinic_id: str | None = None,
    since: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    """Dashboard ``listJobs`` (own clinic, newest first). ``since``
    (ISO-8601) is the desktop delta watermark: only jobs with
    ``updated_at`` at or after it are returned (a job's status moves
    pending → done / failed / cancelled, which moves ``updated_at``)."""
    clinic = await _resolve_clinic(session, auth, clinic_id)
    since_dt = _parse_since(since)
    stmt = select(ClinicAgentJob).where(
        ClinicAgentJob.tenant_id == clinic.tenant_id,
        ClinicAgentJob.clinic_id == clinic.id,
    ).order_by(ClinicAgentJob.created_at.desc()).limit(min(max(limit, 1), 100))
    if status:
        stmt = stmt.where(ClinicAgentJob.status == status)
    if since_dt is not None:
        stmt = stmt.where(ClinicAgentJob.updated_at >= since_dt)
    rows = (await session.execute(stmt)).scalars().all()
    return {"jobs": [_job_out(j) for j in rows]}


def job_idempotency_key(job: ClinicAgentJob) -> str:
    """Deterministic idempotency key for the one message a job may send.

    One job sends at most one message, so the job id alone identifies it.
    The key is stored on the queued ``Message`` (partial unique index on
    (tenant_id, idempotency_key)) so a re-run converges on the existing
    row instead of queueing a second message.
    """
    return f"job:{job.id}"


async def claim_job(
    session: AsyncSession, job: ClinicAgentJob, *, now: datetime | None = None
) -> bool:
    """Atomically claim one due job for this runner (P1-5).

    A single ``UPDATE ... WHERE status='pending'`` (or a stale ``'running'``
    lease) is the claim: the database applies it to at most one row and
    reports how many rows matched, so of two concurrent runners exactly
    one gets rowcount 1 and proceeds. Portable — no ``FOR UPDATE SKIP
    LOCKED``, which SQLite lacks. The claim also bumps ``attempts`` (one
    claim = one run) and is committed at once, so the losing runner sees
    it immediately instead of blocking on a row lock until the batch ends.
    Returns True only for the runner that won the claim.
    """
    now = now or datetime.now(UTC)
    lease_cutoff = now - timedelta(minutes=JOB_CLAIM_LEASE_MIN)
    result = await session.execute(
        update(ClinicAgentJob)
        .where(
            ClinicAgentJob.id == job.id,
            ClinicAgentJob.tenant_id == job.tenant_id,
            ClinicAgentJob.clinic_id == job.clinic_id,
            ClinicAgentJob.run_at <= now,
            or_(
                ClinicAgentJob.status == "pending",
                (ClinicAgentJob.status == "running")
                & (ClinicAgentJob.claimed_at.is_not(None))
                & (ClinicAgentJob.claimed_at < lease_cutoff),
            ),
        )
        .values(
            status="running",
            claimed_at=now,
            attempts=ClinicAgentJob.attempts + 1,
        )
        # No in-Python criteria evaluation: the ORM's default
        # synchronize_session evaluates the WHERE against the session's
        # objects, and SQLite returns naive datetimes, so ``run_at <=
        # now`` (aware) raises TypeError there. The claim is decided by
        # the database (rowcount) and the winner is refreshed below.
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) != 1:
        return False
    await session.commit()
    # The UPDATE ran on the row, not on this ORM object — reload it so
    # the attempts count (and status) read below are the claimed values.
    await session.refresh(job)
    return True


async def _send_job_message(
    session: AsyncSession, clinic: Clinic, job: ClinicAgentJob,
    body: str, template_name: str | None = None,
    template_vars: dict | None = None,
) -> None:
    """Queue one job's outbound message (WhatsApp) through the same
    policy-checked ``add_message`` path as a staff reply. The provider
    send itself is the outbox worker's job — this only durably queues it.

    The send carries the job's idempotency key, and runs inside a
    savepoint: if a lease-overlap race let a second runner queue this
    job's message first, the unique index refuses the second insert and
    only the savepoint rolls back (the session stays usable); the
    already-queued message is then the send, so no duplicate is ever
    created.
    """
    customer = await CustomerService.get_or_create_by_identity(
        session, clinic.tenant_id, channel="whatsapp",
        external_id=job.patient_phone,
    )
    conversation = await ConversationService.get_or_create(
        session, clinic.tenant_id, customer_id=customer.id, channel="whatsapp",
    )
    key = job_idempotency_key(job)
    try:
        async with session.begin_nested():
            await ConversationService.add_message(
                session, clinic.tenant_id, conversation_id=conversation.id,
                direction="outbound", sender_type="ai", body=body,
                template_name=template_name, template_vars=template_vars or {},
                idempotency_key=key,
            )
    except IntegrityError:
        existing = (await session.execute(
            select(Message).where(
                Message.tenant_id == clinic.tenant_id,
                Message.idempotency_key == key,
            )
        )).scalar_one_or_none()
        if existing is None:
            raise
        # Another runner queued this job's message first; that row is the
        # send. Nothing more to do — the job completes as normal below.


async def run_due_jobs_for_clinic(
    session: AsyncSession, clinic: Clinic, *, limit: int = 25
) -> dict:
    """Run one clinic's due jobs (dashboard ``jobs.server.js`` parity).

    Known kinds send their template/text message (queued via the outbox)
    and are marked ``done``; ``waitlist_offer`` also flips the entry to
    ``offered``. ``recall_sweep`` only counts stale patients — it sends
    nothing (recall is marketing; sending needs consent + an approved
    template, which this assembly does not automate). Unknown kinds are
    ``cancelled`` (``module_disabled``). A failed job is retried with
    backoff (5m → 30m → 2h) and only marked ``failed`` after 3 attempts.
    Concurrency (P1-5): two cron runs must never send one job's message
    twice. Each job is first claimed with an atomic UPDATE (see
    ``claim_job``) — only the claimer processes it — and the queued
    message carries the job's idempotency key, so even a claim race that
    slips through (a lease expiring mid-run) converges on one message.

    A job whose appointment was cancelled is never sent — it is marked
    ``cancelled`` (``appointment_cancelled``) instead.

    Late-delivery guard (P0-4): a retried reminder/confirmation must
    never arrive after the appointment it is about, and only for an
    appointment that is still ``confirmed`` — a job whose ``run_at``
    slipped past ``starts_at`` (worker down, retries with backoff) is
    cancelled (``appointment_passed`` / ``appointment_not_confirmed``),
    not sent. ``no_show_followup`` is sent only while the appointment
    is still ``no_show``.
    """
    from app.modules.ai.agents.clinic.jobs import (
        build_booking_confirmation,
        build_no_show_followup,
        build_post_visit_followup,
        build_reminder,
        build_review_request,
        reminders_enabled,
        sweep_no_shows,
    )
    from app.modules.ai.agents.clinic.tools._shared import (
        as_utc_aware,
        format_datetime_label,
    )

    now = datetime.now(UTC)
    # P2-5: mark passed confirmed appointments no_show first, so the
    # no-show follow-up arm below only fires for real no-shows.
    try:
        await sweep_no_shows(session, clinic.tenant_id, clinic.id)
    except Exception:
        pass
    lease_cutoff = now - timedelta(minutes=JOB_CLAIM_LEASE_MIN)
    jobs = (await session.execute(
        select(ClinicAgentJob).where(
            ClinicAgentJob.tenant_id == clinic.tenant_id,
            ClinicAgentJob.clinic_id == clinic.id,
            ClinicAgentJob.run_at <= now,
            # Due = pending, or a claim whose runner died (lease expired).
            or_(
                ClinicAgentJob.status == "pending",
                (ClinicAgentJob.status == "running")
                & (ClinicAgentJob.claimed_at.is_not(None))
                & (ClinicAgentJob.claimed_at < lease_cutoff),
            ),
        ).order_by(ClinicAgentJob.run_at).limit(limit)
    )).scalars().all()
    done = failed = skipped = retried = 0
    for job in jobs:
        if not await claim_job(session, job, now=now):
            # Another runner claimed this job first (or it stopped being
            # due) — it owns the send; this run must not touch it.
            continue
        # The claim already bumped attempts (one claim = one run); this is
        # the attempt number the retry policy below decides on.
        attempts = job.attempts or 0
        try:
            if job.kind not in (
                "booking_confirmation", "reminder_24h", "reminder_2h",
                "no_show_followup", "post_visit", "review_request",
                "treatment_followup", "waitlist_offer", "recall_sweep",
            ):
                job.status = "cancelled"
                job.claimed_at = None
                job.last_error = "module_disabled"
                skipped += 1
                continue
            if job.kind == "recall_sweep":
                cutoff = now - timedelta(days=90)
                stale = (await session.execute(
                    select(func.count()).select_from(Patient).where(
                        Patient.tenant_id == clinic.tenant_id,
                        Patient.clinic_id == clinic.id,
                        Patient.last_visit.is_not(None),
                        Patient.last_visit < cutoff,
                    )
                )).scalar_one()
                job.payload = {**(job.payload or {}), "stale_patients": int(stale),
                               "sent": 0, "note": "recall sends are not automated"}
                job.status = "done"
                job.claimed_at = None
                done += 1
                continue
            appt = None
            if job.appointment_id:
                appt = (await session.execute(
                    select(Appointment).where(Appointment.id == job.appointment_id)
                )).scalar_one_or_none()
            if job.kind == "waitlist_offer":
                entry = None
                entry_id = _parse_uuid(str((job.payload or {}).get("entry_id") or ""))
                if entry_id:
                    entry = (await session.execute(
                        select(WaitlistEntry).where(WaitlistEntry.id == entry_id)
                    )).scalar_one_or_none()
                if entry is None:
                    raise ValueError("waitlist entry not found")
                starts = str((job.payload or {}).get("starts_at") or "")[:16]
                await _send_job_message(
                    session, clinic, job,
                    f"فاضي عندنا ميعاد {starts[11:16] if len(starts) > 11 else starts} — تحب نحجزه لك؟",
                    template_name="waitlist_offer",
                    template_vars={"body_params": [starts[11:16] if len(starts) > 11 else starts]},
                )
                entry.status = "offered"
                job.status = "done"
                job.claimed_at = None
                done += 1
                continue
            if appt is None:
                raise ValueError("appointment not found for job")
            if appt.status == "cancelled":
                # Belt and braces for any job a cancel path missed: never
                # message a patient about an appointment that no longer
                # exists. (waitlist_offer is handled above — its job is
                # *about* a cancelled appointment by design.)
                job.status = "cancelled"
                job.last_error = "appointment_cancelled"
                skipped += 1
                continue
            # The appointment's spoken date+time label, in the order the
            # Meta templates declare it: booking_confirmation {{4}},
            # no_show_followup {{3}}, appointment_reminder {{4}}.
            # (Same rule as jobs._label: a missing start falls back to
            # the patient's preferred time.)
            label_starts = as_utc_aware(appt.starts_at)
            label = (
                format_datetime_label(label_starts)
                if label_starts is not None
                else (appt.preferred_time or "")
            )
            if job.kind in ("booking_confirmation", "reminder_24h", "reminder_2h"):
                # Late-delivery guard (P0-4): reminders/confirmations are
                # only for appointments that are still confirmed, and
                # never after the appointment's start — a retried job
                # whose run_at slipped past starts_at is stale, not
                # late: sending "we're waiting for you" after the visit
                # (or after a cancel the drain above missed) is a false
                # statement from the clinic. Cancel it instead of
                # sending it; the retry loop must not resurrect it.
                if appt.status != "confirmed":
                    job.status = "cancelled"
                    job.last_error = "appointment_not_confirmed"
                    skipped += 1
                    continue
                starts = as_utc_aware(appt.starts_at)
                if starts is not None and now >= starts:
                    job.status = "cancelled"
                    job.last_error = "appointment_passed"
                    skipped += 1
                    continue
            if job.kind == "no_show_followup" and appt.status != "no_show":
                # The follow-up is only for a missed visit: if the
                # appointment is confirmed again (rebooked) or was
                # cancelled after the follow-up was armed, the "we
                # missed you" message is wrong. Cancel it.
                job.status = "cancelled"
                job.last_error = "appointment_not_no_show"
                skipped += 1
                continue
            if job.kind == "booking_confirmation":
                # P1-11: language-aware text, reminder promise only
                # when reminders are actually on (P1-10). The approved
                # Meta template name AND its body variables are passed
                # so the outside-window send carries the parameters
                # Meta requires ({{1}} clinic, {{2}} service,
                # {{3}} doctor, {{4}} date+time label), in order.
                body = build_booking_confirmation(
                    appt, clinic.name,
                    language=clinic.response_language or "ar",
                    reminders_on=reminders_enabled(clinic),
                )
                await _send_job_message(
                    session, clinic, job, body,
                    template_name="booking_confirmation",
                    template_vars={"body_params": [
                        clinic.name, appt.service_name or "",
                        appt.doctor_name or "الفريق", label,
                    ]},
                )
            elif job.kind in ("reminder_24h", "reminder_2h"):
                hours = 24 if job.kind == "reminder_24h" else 2
                body = build_reminder(
                    appt, clinic.name, hours_before=hours,
                    language=clinic.response_language or "ar",
                )
                await _send_job_message(
                    session, clinic, job, body, template_name="appointment_reminder",
                    template_vars={"body_params": [
                        clinic.name, appt.service_name or "",
                        appt.doctor_name or "الفريق", label, str(hours),
                    ]},
                )
            elif job.kind == "no_show_followup":
                await _send_job_message(
                    session, clinic, job,
                    build_no_show_followup(
                        appt, clinic.name,
                        language=clinic.response_language or "ar",
                    ),
                    template_name="no_show_followup",
                    template_vars={"body_params": [
                        clinic.name, appt.service_name or "", label,
                    ]},
                )
            elif job.kind == "post_visit":
                await _send_job_message(
                    session, clinic, job,
                    build_post_visit_followup(
                        appt, clinic.name,
                        language=clinic.response_language or "ar",
                    ),
                    template_name="post_visit",
                    template_vars={"body_params": [clinic.name]},
                )
            elif job.kind == "review_request":
                await _send_job_message(
                    session, clinic, job, build_review_request(appt, clinic.name),
                    template_name="review_request",
                    template_vars={"body_params": [clinic.name]},
                )
            elif job.kind == "treatment_followup":
                await _send_job_message(
                    session, clinic, job,
                    f"نتمنى تكون بخير بعد {appt.service_name or 'زيارتك'}. "
                    "لو محتاج نراجع خطة العلاج مع الدكتور، رد علينا.",
                    template_name="treatment_followup",
                    template_vars={"body_params": [appt.service_name or "زيارتك"]},
                )
            job.status = "done"
            job.claimed_at = None
            job.last_error = None
            done += 1
        except Exception as exc:  # noqa: BLE001 — one job must not stop the batch
            job.last_error = str(exc)[:200]
            if attempts < MAX_JOB_ATTEMPTS:
                minutes = JOB_RETRY_DELAYS_MIN[min(max(attempts, 1) - 1, len(JOB_RETRY_DELAYS_MIN) - 1)]
                job.status = "pending"
                job.claimed_at = None
                job.run_at = datetime.now(UTC) + timedelta(minutes=minutes)
                retried += 1
            else:
                job.status = "failed"
                job.claimed_at = None
                failed += 1
        await session.flush()
    await session.commit()
    return {"total": len(jobs), "done": done, "failed": failed,
            "skipped": skipped, "retried": retried}


async def _run_worker_cycle_for_clinic(session, clinic):
    """One worker cycle (webhook drain + outbound drain) for a clinic.

    Never raises — a worker failure must not fail the whole cron call;
    the per-clinic result carries the error instead."""
    try:
        return await run_worker_cycle(session, clinic.tenant_id)
    except Exception as exc:  # noqa: BLE001 — worker must not kill the cron
        return {"error": str(exc)[:200]}


@router.post("/jobs/run-now")
async def run_due_jobs(
    clinic_id: str | None = None, auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Manual 'run jobs' button (dashboard ``runDueJobs``), own clinic."""
    clinic = await _resolve_clinic(session, auth, clinic_id)
    jobs = await run_due_jobs_for_clinic(session, clinic)
    worker = await _run_worker_cycle_for_clinic(session, clinic)
    return {**jobs, **worker}


class JobsRunRequest(BaseModel):
    clinic_id: str | None = None
    tenant_id: str | None = None


@router.post("/jobs/run")
async def run_jobs_cron(
    request: Request, body: JobsRunRequest | None = None,
    session: AsyncSession = Depends(_get_session),
):
    """External-cron entry point (audit P0-3). No Bearer token — the
    shared secret ``JOBS_RUN_SECRET`` in the ``x-jobs-secret`` header is
    the only credential. Unset secret → 503; wrong secret → 401.
    Runs due jobs for every clinic (max 100 per call), or one clinic
    when ``clinic_id`` / ``tenant_id`` is given, then one WhatsApp
    worker cycle per clinic (webhook drain + outbound drain) so the
    jobs' messages actually go out. One clinic failing never stops
    the rest."""
    _require_jobs_secret(request)
    if body and body.clinic_id:
        cid = _parse_uuid(body.clinic_id)
        clinic = (await session.execute(select(Clinic).where(Clinic.id == cid))).scalar_one_or_none() if cid else None
        clinics = [clinic] if clinic else []
    elif body and body.tenant_id:
        tid = _parse_uuid(body.tenant_id)
        clinics = []
        if tid:
            one = await _load_clinic(session, tid)
            clinics = [one] if one else []
    else:
        clinics = (await session.execute(
            select(Clinic).order_by(Clinic.created_at.desc()).limit(100))).scalars().all()
    results = []
    for clinic in clinics:
        try:
            summary = await run_due_jobs_for_clinic(session, clinic)
            worker = await _run_worker_cycle_for_clinic(session, clinic)
            results.append({"clinic_id": str(clinic.id), **summary, **worker})
        except Exception as exc:  # noqa: BLE001 — per-clinic isolation
            results.append({"clinic_id": str(clinic.id), "error": str(exc)[:200]})
    return {"ok": True, "clinics": len(results), "results": results}


# ------------------------------------------------------- jobs health

#: ``GET /api/jobs/health`` thresholds (see API-CONTRACT.md §Jobs
#: health). Degraded when the oldest still-pending work is older than
#: one Railway jobs-cron interval (5 min), when any webhook event is
#: dead or any job failed (both need a human), or when no drain has
#: completed successfully in an hour — a silent scheduler looks
#: healthy on empty queues, so the last-run age is the tripwire for it.
JOBS_HEALTH_MAX_PENDING_AGE_SECONDS = 300
JOBS_HEALTH_MAX_LAST_RUN_AGE_SECONDS = 3600


def _require_jobs_secret(request: Request) -> None:
    """Shared-secret gate for the cron surface (audit P0-3). Unset
    secret → 503; wrong secret → 401 (constant-time compare)."""
    expected = get_settings().jobs_run_secret
    if not expected:
        raise HTTPException(status_code=503, detail="JOBS_RUN_SECRET is not configured")
    provided = (request.headers.get("x-jobs-secret") or "") if request else ""
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


def _health_as_utc(value: datetime | None) -> datetime | None:
    """Naive datetimes read back from SQLite are UTC by convention
    (the worker module has the same rule); aware values pass through."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def get_jobs_health(
    session: AsyncSession, *, now: datetime | None = None
) -> dict:
    """Queue-depth health of the worker drain, across all tenants.

    ``status`` is ``healthy`` unless one of the thresholds above is
    crossed. ``oldest_pending_age_seconds`` is the age of the oldest
    still-unprocessed work (pending webhook event, due job, or queued
    outbound WhatsApp message) — the inbound-wait latency a patient
    is experiencing right now. ``last_successful_run`` is the latest
    timestamp at which a drain demonstrably completed work (a webhook
    event marked ``processed``, or its ``webhook.ingest`` outbox event
    marked done); it is ``null`` until the first successful drain.
    Counts are exact, not sampled.
    """
    from app.core.events.writer import OutboxEvent

    now = _health_as_utc(now) or datetime.now(UTC)

    async def _count(stmt) -> int:
        return int((await session.execute(stmt)).scalar_one() or 0)

    async def _min_ts(stmt):
        return _health_as_utc((await session.execute(stmt)).scalar_one_or_none())

    pending_webhook_oldest = await _min_ts(
        select(func.min(WebhookEvent.created_at)).where(
            WebhookEvent.processing_status == "pending"
        )
    )
    due_job_oldest = await _min_ts(
        select(func.min(ClinicAgentJob.run_at)).where(
            ClinicAgentJob.status == "pending",
            ClinicAgentJob.run_at <= now,
        )
    )
    queued_message_oldest = await _min_ts(
        select(func.min(Message.created_at)).where(
            Message.direction == "outbound",
            Message.channel == "whatsapp",
            Message.status == "queued",
        )
    )
    pending_oldest = min(
        (ts for ts in (pending_webhook_oldest, due_job_oldest, queued_message_oldest)
         if ts is not None),
        default=None,
    )
    oldest_pending_age = (
        max(0, int((now - pending_oldest).total_seconds()))
        if pending_oldest is not None else None
    )

    last_processed = _health_as_utc(
        (await session.execute(
            select(func.max(WebhookEvent.updated_at)).where(
                WebhookEvent.processing_status == "processed"
            )
        )).scalar_one_or_none()
    )
    last_outbox = _health_as_utc(
        (await session.execute(
            select(func.max(OutboxEvent.processed_at)).where(
                OutboxEvent.event_type == "webhook.ingest",
                OutboxEvent.processed_at.is_not(None),
            )
        )).scalar_one_or_none()
    )
    last_run = max(
        (ts for ts in (last_processed, last_outbox) if ts is not None),
        default=None,
    )
    last_run_age = (
        max(0, int((now - last_run).total_seconds()))
        if last_run is not None else None
    )

    pending = {
        "webhook_events": await _count(
            select(func.count(WebhookEvent.id)).where(
                WebhookEvent.processing_status == "pending")),
        "due_jobs": await _count(
            select(func.count(ClinicAgentJob.id)).where(
                ClinicAgentJob.status == "pending",
                ClinicAgentJob.run_at <= now)),
        "queued_messages": await _count(
            select(func.count(Message.id)).where(
                Message.direction == "outbound",
                Message.channel == "whatsapp",
                Message.status == "queued")),
    }
    failed = {
        "webhook_events": await _count(
            select(func.count(WebhookEvent.id)).where(
                WebhookEvent.processing_status == "failed")),
        "jobs": await _count(
            select(func.count(ClinicAgentJob.id)).where(
                ClinicAgentJob.status == "failed")),
        "messages": await _count(
            select(func.count(Message.id)).where(
                Message.direction == "outbound",
                Message.channel == "whatsapp",
                Message.status == "failed")),
    }
    dead = {
        "webhook_events": await _count(
            select(func.count(WebhookEvent.id)).where(
                WebhookEvent.processing_status == "dead")),
    }
    degraded = (
        (oldest_pending_age is not None
         and oldest_pending_age > JOBS_HEALTH_MAX_PENDING_AGE_SECONDS)
        or dead["webhook_events"] > 0
        or failed["jobs"] > 0
        or (last_run_age is not None
            and last_run_age > JOBS_HEALTH_MAX_LAST_RUN_AGE_SECONDS)
    )
    return {
        "status": "degraded" if degraded else "healthy",
        "checked_at": now.isoformat(),
        "oldest_pending_age_seconds": oldest_pending_age,
        "pending": pending,
        "failed": failed,
        "dead": dead,
        "last_successful_run": last_run.isoformat() if last_run else None,
        "last_successful_run_age_seconds": last_run_age,
        "thresholds": {
            "max_pending_age_seconds": JOBS_HEALTH_MAX_PENDING_AGE_SECONDS,
            "max_last_run_age_seconds": JOBS_HEALTH_MAX_LAST_RUN_AGE_SECONDS,
        },
    }


@router.get("/jobs/health")
async def jobs_health(
    request: Request, session: AsyncSession = Depends(_get_session),
):
    """Queue health for the worker drain — same shared secret as
    ``POST /api/jobs/run`` (503 when ``JOBS_RUN_SECRET`` is unset,
    401 on a wrong secret). Point an uptime monitor at it: ``healthy``
    means the drain is keeping up; ``degraded`` means pending work is
    older than 5 min, something is dead/failed, or no drain has
    completed in an hour. See ``get_jobs_health`` for the fields."""
    _require_jobs_secret(request)
    return await get_jobs_health(session)


# ------------------------------------------------------------------- waitlist

@router.get("/waitlist")
async def list_waitlist(
    status: str | None = None, limit: int = 50, clinic_id: str | None = None,
    since: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    clinic = await _resolve_clinic(session, auth, clinic_id)
    since_dt = _parse_since(since)
    stmt = select(WaitlistEntry).where(
        WaitlistEntry.tenant_id == clinic.tenant_id,
        WaitlistEntry.clinic_id == clinic.id,
    ).order_by(WaitlistEntry.created_at).limit(min(max(limit, 1), 200))
    if status:
        stmt = stmt.where(WaitlistEntry.status == status)
    if since_dt is not None:
        stmt = stmt.where(WaitlistEntry.updated_at >= since_dt)
    rows = (await session.execute(stmt)).scalars().all()
    return {"entries": [
        {"id": str(e.id), "clinic_id": str(e.clinic_id),
         "patient_phone": e.patient_phone, "patient_name": e.patient_name,
         "service_id": _s(e.service_id), "doctor_id": _s(e.doctor_id),
         "preferred_date": _s(e.preferred_date), "status": e.status,
         "created_at": _s(e.created_at), "updated_at": _s(e.updated_at)}
        for e in rows
    ]}


class WaitlistCreateRequest(BaseModel):
    patient_phone: str = Field(min_length=3, max_length=31)
    patient_name: str | None = None
    service_id: str | None = None
    doctor_id: str | None = None
    preferred_date: str | None = None
    # Desktop outbox replay key: a retried create carrying the same key
    # returns the already-created entry (200) instead of a second one.
    idempotency_key: str | None = Field(default=None, max_length=128)


@router.post("/waitlist", status_code=201)
async def create_waitlist_entry(
    body: WaitlistCreateRequest, response: Response, clinic_id: str | None = None,
    auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session),
):
    from sqlalchemy.exc import IntegrityError

    clinic = await _resolve_clinic(session, auth, clinic_id)
    # Idempotent retry: the same key already created this entry.
    if body.idempotency_key:
        existing = (await session.execute(
            select(WaitlistEntry).where(
                WaitlistEntry.tenant_id == clinic.tenant_id,
                WaitlistEntry.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none()
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "patient_phone": existing.patient_phone,
                    "status": existing.status}
    preferred = None
    if body.preferred_date:
        try:
            preferred = datetime.fromisoformat(body.preferred_date).date()
        except ValueError:
            raise HTTPException(status_code=422, detail="preferred_date must be YYYY-MM-DD")
    entry = WaitlistEntry(
        tenant_id=clinic.tenant_id, clinic_id=clinic.id,
        patient_phone=body.patient_phone, patient_name=body.patient_name,
        service_id=_parse_uuid(body.service_id), doctor_id=_parse_uuid(body.doctor_id),
        preferred_date=preferred, status="waiting",
        idempotency_key=body.idempotency_key,
    )
    # Same savepoint pattern as create_service: the partial unique
    # index is the backstop for a race past the lookup.
    try:
        async with session.begin_nested():
            session.add(entry)
            await session.flush()
    except IntegrityError:
        existing = (await session.execute(
            select(WaitlistEntry).where(
                WaitlistEntry.tenant_id == clinic.tenant_id,
                WaitlistEntry.idempotency_key == body.idempotency_key,
            )
        )).scalar_one_or_none() if body.idempotency_key else None
        if existing is not None:
            response.status_code = 200
            return {"id": str(existing.id), "patient_phone": existing.patient_phone,
                    "status": existing.status}
        raise
    await session.commit()
    return {"id": str(entry.id), "patient_phone": entry.patient_phone, "status": "waiting"}


@router.patch("/waitlist/{entry_id}")
async def update_waitlist_entry(entry_id: str, body: dict, auth: DashboardAuth = Auth, session: AsyncSession = Depends(_get_session)):
    if body.get("status") not in ("waiting", "offered", "booked", "cancelled"):
        raise HTTPException(status_code=422, detail="invalid status")
    eid = _parse_uuid(entry_id)
    entry = (await session.execute(select(WaitlistEntry).where(WaitlistEntry.id == eid))).scalar_one_or_none() if eid else None
    if entry is None or (not auth.is_admin and entry.tenant_id != auth.tenant_id):
        raise HTTPException(status_code=404, detail="waitlist entry not found")
    entry.status = body["status"]
    await session.commit()
    return {"id": str(entry.id), "status": entry.status}
