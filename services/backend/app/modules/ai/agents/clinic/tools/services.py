"""Service tools: search_services, get_service_details, get_service_photos.

Ported from the store agent's ``tools/catalog.py`` per AGENT-CLINIC-PLAN.md
§2 rows 1–3: the Arabic matching machinery is kept (folding, clitic
stripping, word arms), the commerce is dropped — product/variant →
service, price tiers → flat service price, stock/availability → gone
(availability is a slot, handled by ``get_free_slots``).

Matching is done in Python over the clinic's own service rows, not in
Postgres (no ``pg_trgm`` / ``tsquery`` here): the same folding rules,
the same "no match after 2 tries → say so plainly" prompt rule, the
same ``total_matches`` that grounds a "none" reply (the ledger records
the 0 as a fact).
"""

from __future__ import annotations

import uuid

from pydantic import Field
from sqlalchemy import select

from app.core.errors import DomainError, NotFoundError
from app.modules.ai.agents.clinic.models import ClinicService, Doctor
from app.modules.ai.agents.clinic.tools._shared import (
    _StrictArgs,
    _fold_arabic,
    _money,
    _strip_clitic,
    _word_arms,
    ToolContext,
)


class SearchServicesArgs(_StrictArgs):
    """Search clinic services by name or symptom words."""

    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=5, ge=1, le=10)


def _query_words(query: str) -> list[str]:
    """Folded, de-duplicated content words of the patient's query."""
    words = []
    for raw in _fold_arabic(query).split():
        stem = _strip_clitic(raw)
        if stem and stem not in words:
            words.append(stem)
    return words[:8]


def _match_score(words: list[str], haystack_folded: str) -> int:
    """How many query words match the (folded) service text, by any arm."""
    score = 0
    for word in words:
        if any(arm in haystack_folded for arm in _word_arms(word)):
            score += 1
    return score


async def _search_services(
    ctx: ToolContext, *, query: str, limit: int = 5
) -> dict:
    """Search services by name/symptom words, best match first."""
    words = _query_words(query)
    rows = (
        await ctx.session.execute(
            select(ClinicService).where(
                ClinicService.tenant_id == ctx.tenant_id,
                ClinicService.clinic_id == ctx.clinic.id,
                ClinicService.is_active.is_(True),
            )
        )
    ).scalars().all()

    scored: list[tuple[int, ClinicService]] = []
    for service in rows:
        haystack = _fold_arabic(f"{service.name} {service.description or ''}")
        score = _match_score(words, haystack)
        if score:
            scored.append((score, service))
    scored.sort(key=lambda item: (-item[0], item[1].name))
    total = len(scored)

    items = []
    for _score, service in scored[:limit]:
        item = {
            "service_id": str(service.id),
            "name": service.name,
            "description": service.description,
            "duration_minutes": service.duration_minutes,
        }
        if ctx.show_prices:
            item["price"] = _money(service.price)
            item["currency"] = ctx.clinic.currency
        items.append(item)
    result: dict = {"total_matches": total, "services": items}
    if not ctx.show_prices:
        result["note"] = "الأسعار مش منشورة — متذكرش سعر، قول إن الفريق بيأكد السعر."
    if total == 0:
        result["note"] = "مفيش خدمة مطابقة لوصف المريض."
    return result


class GetServiceDetailsArgs(_StrictArgs):
    """One service, by the id search_services returned."""

    service_id: str = Field(min_length=1, max_length=64)


async def _get_service_details(ctx: ToolContext, *, service_id: str) -> dict:
    """Full service: description, duration, price, doctor(s), prep/aftercare."""
    try:
        service_uuid = uuid.UUID(service_id)
    except ValueError as exc:
        raise DomainError("service_id is not a valid uuid") from exc
    service = (
        await ctx.session.execute(
            select(ClinicService).where(
                ClinicService.tenant_id == ctx.tenant_id,
                ClinicService.clinic_id == ctx.clinic.id,
                ClinicService.id == service_uuid,
            )
        )
    ).scalar_one_or_none()
    if service is None or not service.is_active:
        raise NotFoundError("service not found")

    doctors = []
    if service.doctor_ids:
        rows = (
            await ctx.session.execute(
                select(Doctor).where(
                    Doctor.tenant_id == ctx.tenant_id,
                    Doctor.id.in_([uuid.UUID(str(d)) for d in service.doctor_ids]),
                    Doctor.is_active.is_(True),
                )
            )
        ).scalars().all()
        doctors = [
            {"doctor_id": str(d.id), "name": d.name, "title": d.title, "specialty": d.specialty}
            for d in rows
        ]
    else:
        rows = (
            await ctx.session.execute(
                select(Doctor).where(
                    Doctor.tenant_id == ctx.tenant_id,
                    Doctor.clinic_id == ctx.clinic.id,
                    Doctor.is_active.is_(True),
                )
            )
        ).scalars().all()
        doctors = [
            {"doctor_id": str(d.id), "name": d.name, "title": d.title, "specialty": d.specialty}
            for d in rows
        ]

    result: dict = {
        "service_id": str(service.id),
        "name": service.name,
        "description": service.description,
        "duration_minutes": service.duration_minutes,
        "doctors": doctors,
        "prep_instructions": service.prep_instructions,
        "aftercare": service.aftercare,
    }
    if ctx.show_prices:
        result["price"] = _money(service.price)
        result["currency"] = ctx.clinic.currency
    else:
        result["note"] = "الأسعار مش منشورة — متذكرش سعر، قول إن الفريق بيأكد السعر."
    return result


class GetServicePhotosArgs(_StrictArgs):
    """Photos for one service (ids only — the server attaches the media)."""

    service_id: str = Field(min_length=1, max_length=64)


async def _get_service_photos(ctx: ToolContext, *, service_id: str) -> dict:
    """Clinic/service photo keys, ids only.

    Optional tool: only when the clinic wants to show photos. Never
    auto-send before/after photos as "proof" of results — a before/after
    photo is marketing material, not a medical claim.
    """
    try:
        service_uuid = uuid.UUID(service_id)
    except ValueError as exc:
        raise DomainError("service_id is not a valid uuid") from exc
    service = (
        await ctx.session.execute(
            select(ClinicService).where(
                ClinicService.tenant_id == ctx.tenant_id,
                ClinicService.clinic_id == ctx.clinic.id,
                ClinicService.id == service_uuid,
            )
        )
    ).scalar_one_or_none()
    if service is None:
        raise NotFoundError("service not found")
    return {
        "service_id": str(service.id),
        "photo_keys": list(service.photo_keys or []),
        "note": "مفاتيح الصور بس — السيرفر هو اللي بيبعت الصور نفسها.",
    }


class LookupServiceArgs(_StrictArgs):
    """One service lookup: search by words OR fetch by id (P1-6).

    ``query`` searches by name/symptom words; ``service_id`` fetches
    one service with full details + photo keys. Both may be given —
    the id wins. At least one is required; every field is nullable
    (P1-7) so the model asks instead of inventing an id.
    """

    query: str | None = Field(default=None, min_length=1, max_length=500)
    service_id: str | None = Field(default=None, min_length=1, max_length=64)
    limit: int = Field(default=5, ge=1, le=10)


async def _lookup_service(
    ctx: ToolContext,
    *,
    query: str | None = None,
    service_id: str | None = None,
    limit: int = 5,
) -> dict:
    """Merged service lookup (P1-6): search + details + photos in one tool.

    One search-then-fetch pair instead of three calls to learn one
    service: by id it returns the full details (description, duration,
    price, doctors, prep/aftercare) PLUS photo keys; by query it
    returns the search results (name, price, duration).
    """
    if service_id:
        details = await _get_service_details(ctx, service_id=service_id)
        photos = await _get_service_photos(ctx, service_id=service_id)
        return {**details, "photo_keys": photos.get("photo_keys") or []}
    if query:
        return await _search_services(ctx, query=query, limit=limit)
    raise DomainError("lookup_service needs query or service_id")
