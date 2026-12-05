"""Desktop offline sync — delta pull (``GET /api/sync/delta``).

One endpoint for the desktop app's incremental sync: everything that
changed in the clinic since the client's watermark, plus the ids of
rows that vanished. The web dashboard keeps using the per-resource
list endpoints (which also accept ``?since=``); this endpoint is only
the batched form of the same reads, so the desktop needs one request
per sync instead of one per resource.

Watermark contract
------------------
``since`` is an ISO-8601 timestamp and is INCLUSIVE: rows with
``updated_at >= since`` are returned. The response carries
``server_time`` — the server clock read BEFORE the queries ran — and
the client stores that as its next ``since``. Inclusive + upsert-by-id
makes re-delivered boundary rows harmless, and makes resuming a
truncated page safe: if a section reports ``truncated: true``, the
client repeats the call with ``since`` set to that section's last
returned ``updated_at`` and gets the cut-off rows (plus the boundary
rows again) instead of silently skipping them.

Every resource below is tenant-scoped exactly like the dashboard
endpoints (the token's ``tenant_id`` is authoritative; admins may
pass ``clinic_id``). ``clinic`` / ``agent_config`` are present only
when the clinic's settings actually changed since the watermark —
otherwise they are ``null`` and the client keeps its copy.

Deletes
-------
Appointments, patients and waitlist entries are never hard-deleted
(they change status instead), so their changes ride ``updated_at``.
Services, doctors, staff memberships, invitations and jobs ARE
hard-deleted; each delete path writes a ``sync_deletions`` tombstone
in the same transaction, and those ids come back under ``deleted``.
Conversations and messages are soft-deleted (``deleted_at`` /
``deleted`` flag) and surface the same way. A deleted row appears
ONLY under ``deleted``, never in its section.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.models import (
    Appointment,
    ClinicAgentJob,
    ClinicKnowledgeItem,
    ClinicLlmKey,
    ClinicService,
    Doctor,
    Patient,
    SyncDeletion,
    WaitlistEntry,
)
from app.modules.conversations.models import Conversation, Message
from app.modules.customers.models import Customer
from app.modules.identity.models import StaffInvitation, TenantUser, User
from app.routers.dashboard import (
    Auth,
    DashboardAuth,
    _appointment_out,
    _conversation_out,
    _get_session,
    _invitation_out,
    _job_out,
    _last_previews,
    _message_out,
    _parse_since,
    _resolve_clinic,
    _s,
    get_agent_config,
)

router = APIRouter(prefix="/api/sync", tags=["sync"])

# One section never returns more than this many rows; see the module
# docstring for how the client resumes a truncated page.
DEFAULT_LIMIT = 500
MAX_LIMIT = 1000

#: Tombstone resources, in the same keys the response uses under
#: ``deleted``.
DELETION_RESOURCES = ("services", "doctors", "staff", "invitations", "jobs")


def _clinic_settings_out(clinic) -> dict:
    """The clinic's scalar settings (the ``<Clinic>`` shape minus the
    nested services / doctors / faq lists, which have their own delta
    sections — ``agent_config`` carries the faq)."""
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
        "created_at": _s(clinic.created_at), "updated_at": _s(clinic.updated_at),
    }


def _patient_out(p: Patient) -> dict:
    return {
        "id": str(p.id), "clinic_id": str(p.clinic_id) if p.clinic_id else None,
        "phone": p.phone, "name": p.name, "visits": p.visits,
        "last_visit": _s(p.last_visit), "notes": p.notes,
        "created_at": _s(p.created_at), "updated_at": _s(p.updated_at),
    }


def _service_out(r: ClinicService) -> dict:
    return {
        "id": str(r.id), "name": r.name, "description": r.description,
        "price": _s(r.price), "duration_minutes": r.duration_minutes,
        "prep_instructions": r.prep_instructions, "aftercare": r.aftercare,
        "doctor_ids": r.doctor_ids or [], "is_active": r.is_active,
        "created_at": _s(r.created_at), "updated_at": _s(r.updated_at),
    }


def _doctor_out(r: Doctor) -> dict:
    return {
        "id": str(r.id), "name": r.name, "title": r.title,
        "specialty": r.specialty, "working_hours": r.working_hours or [],
        "days_off": r.days_off or [], "is_active": r.is_active,
        "created_at": _s(r.created_at), "updated_at": _s(r.updated_at),
    }


def _staff_out(tu: TenantUser, u: User, clinic_id: uuid.UUID | None) -> dict:
    return {
        "id": str(tu.id), "user_id": str(u.id), "email": u.email,
        "name": u.full_name,
        "clinic_id": str(clinic_id) if clinic_id else None,
        "staff_role": tu.role_code or "reception", "active": bool(u.is_active),
        "created_at": _s(tu.created_at), "updated_at": _s(tu.updated_at),
    }


def _waitlist_out(e: WaitlistEntry) -> dict:
    return {
        "id": str(e.id), "clinic_id": str(e.clinic_id),
        "patient_phone": e.patient_phone, "patient_name": e.patient_name,
        "service_id": _s(e.service_id), "doctor_id": _s(e.doctor_id),
        "preferred_date": _s(e.preferred_date), "status": e.status,
        "created_at": _s(e.created_at), "updated_at": _s(e.updated_at),
    }


def _since_clause(column, since: datetime | None):
    """The watermark predicate, or None for a full pull."""
    return column >= since if since is not None else None


def _aware(value: datetime | None) -> datetime | None:
    """An ORM-loaded datetime as an aware UTC instant (SQLite returns
    naive values; the storage rule is "naive means UTC", same as ``_s``)."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _changed(session: AsyncSession, stmt, limit: int):
    """Run a watermark-ordered query; returns (rows, truncated)."""
    rows = (await session.execute(stmt.limit(limit + 1))).scalars().all()
    truncated = len(rows) > limit
    return rows[:limit], truncated


@router.get("/delta")
async def sync_delta(
    since: str | None = Query(default=None, description="ISO-8601 watermark; omit for a full pull"),
    clinic_id: str | None = None,
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    auth: DashboardAuth = Auth,
    session: AsyncSession = Depends(_get_session),
):
    """Delta pull for the desktop offline app (see module docstring)."""
    clinic = await _resolve_clinic(session, auth, clinic_id)
    since_dt = _parse_since(since)
    # The watermark for the NEXT pull: read before the queries run, so
    # a row committed while this pull is in flight has updated_at >
    # server_time and is picked up next time instead of skipped.
    server_time = datetime.now(UTC)
    tenant_id = clinic.tenant_id
    truncated: dict[str, bool] = {}

    def _stmt(model, *extra):
        stmt = (
            select(model)
            .where(model.tenant_id == tenant_id)
            .order_by(model.updated_at.asc().nullslast(), model.id.asc())
        )
        if hasattr(model, "clinic_id"):
            stmt = stmt.where(model.clinic_id == clinic.id)
        clause = _since_clause(model.updated_at, since_dt)
        if clause is not None:
            stmt = stmt.where(clause)
        for condition in extra:
            stmt = stmt.where(condition)
        return stmt

    # --- settings: the clinic row itself, plus anything the agent
    # config derives from that lives in another table (faq items,
    # the per-clinic LLM key). A faq-only change moves no clinic
    # column, so the clinic row alone cannot be the watermark.
    settings_changed = (
        since_dt is None
        or (_aware(clinic.updated_at) is not None
            and _aware(clinic.updated_at) >= since_dt)
    )
    if since_dt is not None and not settings_changed:
        faq_changed = (
            await session.execute(
                select(ClinicKnowledgeItem.id).where(
                    ClinicKnowledgeItem.tenant_id == tenant_id,
                    ClinicKnowledgeItem.clinic_id == clinic.id,
                    ClinicKnowledgeItem.source_type == "faq",
                    ClinicKnowledgeItem.updated_at >= since_dt,
                ).limit(1)
            )
        ).first() is not None
        llm_key_changed = (
            await session.execute(
                select(ClinicLlmKey.id).where(
                    ClinicLlmKey.tenant_id == tenant_id,
                    ClinicLlmKey.clinic_id == clinic.id,
                    ClinicLlmKey.updated_at >= since_dt,
                ).limit(1)
            )
        ).first() is not None
        settings_changed = faq_changed or llm_key_changed

    clinic_out = _clinic_settings_out(clinic) if settings_changed else None
    agent_config = None
    if settings_changed:
        agent_config = await get_agent_config(
            clinic_id=str(clinic.id), auth=auth, session=session)

    # --- appointments / patients / services / doctors / staff / jobs /
    # waitlist / invitations: rows changed since the watermark.
    appts, truncated["appointments"] = await _changed(
        session, _stmt(Appointment), limit)
    patients, truncated["patients"] = await _changed(
        session, _stmt(Patient), limit)
    services, truncated["services"] = await _changed(
        session, _stmt(ClinicService), limit)
    doctors, truncated["doctors"] = await _changed(
        session, _stmt(Doctor), limit)
    staff_stmt = (
        select(TenantUser)
        .where(TenantUser.tenant_id == tenant_id)
        .order_by(TenantUser.updated_at.asc().nullslast(), TenantUser.id.asc())
    )
    staff_clause = _since_clause(TenantUser.updated_at, since_dt)
    if staff_clause is not None:
        staff_stmt = staff_stmt.where(staff_clause)
    staff_rows, truncated["staff"] = await _changed(session, staff_stmt, limit)
    jobs, truncated["jobs"] = await _changed(
        session, _stmt(ClinicAgentJob), limit)
    waitlist, truncated["waitlist"] = await _changed(
        session, _stmt(WaitlistEntry), limit)
    invitations, truncated["invitations"] = await _changed(
        session, _stmt(StaffInvitation), limit)

    staff_users = {}
    if staff_rows:
        staff_users = {
            str(u.id): u
            for u in (await session.execute(
                select(User).where(
                    User.id.in_([tu.user_id for tu in staff_rows]))
            )).scalars().all()
        }

    # --- conversations + messages: new/changed rows, excluding the
    # soft-deleted ones (those go under ``deleted`` only).
    conv_rows, truncated["conversations"] = await _changed(
        session,
        _stmt(Conversation, Conversation.deleted_at.is_(None)),
        limit,
    )
    conv_customers = {}
    if conv_rows:
        conv_customers = {
            str(c.id): c
            for c in (await session.execute(
                select(Customer).where(
                    Customer.id.in_([cv.customer_id for cv in conv_rows]))
            )).scalars().all()
        }
    previews = await _last_previews(
        session, tenant_id, [c.id for c in conv_rows])
    msg_rows, truncated["messages"] = await _changed(
        session,
        # `deleted` is nullable: "not deleted" is "is not True", so a
        # row that somehow carries NULL is still a live message.
        _stmt(Message, Message.deleted.is_not(True)),
        limit,
    )

    # --- deletes: hard-delete tombstones + soft-deleted inbox rows.
    deleted: dict[str, list[str]] = {}
    for resource in DELETION_RESOURCES:
        tomb_stmt = (
            select(SyncDeletion.resource_id)
            .where(
                SyncDeletion.tenant_id == tenant_id,
                SyncDeletion.resource == resource,
            )
            .order_by(SyncDeletion.deleted_at.asc())
        )
        tomb_clause = _since_clause(SyncDeletion.deleted_at, since_dt)
        if tomb_clause is not None:
            tomb_stmt = tomb_stmt.where(tomb_clause)
        tomb_rows = (await session.execute(tomb_stmt.limit(limit + 1))).all()
        truncated[f"deleted_{resource}"] = len(tomb_rows) > limit
        deleted[resource] = [str(rid) for (rid,) in tomb_rows[:limit]]

    async def _soft_deleted_ids(model, condition, key):
        stmt = select(model.id).where(
            model.tenant_id == tenant_id, condition)
        clause = _since_clause(model.updated_at, since_dt)
        if clause is not None:
            stmt = stmt.where(clause)
        rows = (await session.execute(stmt.limit(limit + 1))).all()
        truncated[key] = len(rows) > limit
        return [str(row_id) for (row_id,) in rows[:limit]]

    deleted["conversations"] = await _soft_deleted_ids(
        Conversation, Conversation.deleted_at.is_not(None),
        "deleted_conversations")
    deleted["messages"] = await _soft_deleted_ids(
        Message, Message.deleted.is_(True), "deleted_messages")

    conversations_out = []
    for conv in conv_rows:
        item = _conversation_out(conv, conv_customers.get(str(conv.customer_id)))
        item["last_preview"] = previews.get(str(conv.id))
        item["clinic_id"] = str(clinic.id)
        conversations_out.append(item)

    return {
        "since": since,
        "server_time": _s(server_time),
        "clinic_id": str(clinic.id),
        "clinic": clinic_out,
        "agent_config": agent_config,
        "appointments": [_appointment_out(a) for a in appts],
        "patients": [_patient_out(p) for p in patients],
        "services": [_service_out(s) for s in services],
        "doctors": [_doctor_out(d) for d in doctors],
        "staff": [
            _staff_out(tu, staff_users[str(tu.user_id)], clinic.id)
            for tu in staff_rows
            if str(tu.user_id) in staff_users
        ],
        "invitations": [
            {**_invitation_out(inv, clinic.name),
             "updated_at": _s(inv.updated_at)}
            for inv in invitations
        ],
        "conversations": conversations_out,
        "messages": [_message_out(m) for m in msg_rows],
        "jobs": [_job_out(j) for j in jobs],
        "waitlist": [_waitlist_out(e) for e in waitlist],
        "deleted": deleted,
        "truncated": truncated,
    }
