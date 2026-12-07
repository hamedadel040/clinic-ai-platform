"""Clinic Assistant tools — the FOUR read-only staff tools (DESIGN.md §3.4).

Tool-count principle (Hamed, 2026-12-05): FEW broad tools, not many
narrow ones. Related lookups are merged into one tool with a ``section``
argument, keeping the same coverage. Each tool has one sharp, distinct
description so the model picks correctly; a long list of narrow tools
is a worse design. There is NO write tool in this registry: a model
that invents ``book_appointment`` gets an error, never a booking.

Role enforcement happens at retrieval, not at display (DESIGN.md §4.1):
every tool declares ``allowed_roles`` and ``dispatch`` refuses a
disallowed tool BEFORE any data is read. V1 data is operational-only
(schedules, contact + booking history, services/prices, inbox,
booking/no-show counts) — no clinical notes, no revenue — so all four
staff roles (admin/owner/manager/reception) may use all v1 tools. The
mechanism exists so v2 can restrict future tools (finance →
owner/manager only; clinical notes → doctor/owner only). Intended
matrix, documented here per the design:

    | Data (when it exists)             | Owner/Manager | Doctor | Receptionist |
    | Today's schedule, all doctors     | Yes           | Yes    | Yes          |
    | Patient contact + booking history | Yes           | Yes    | Yes          |
    | Clinical notes / treatment plans  | Yes           | Yes (own patients) | **No** |
    | Services & prices                 | Yes           | Yes    | Yes          |
    | Inbox messages                    | Yes           | Own patients | Yes (triage) |
    | Revenue / financial reports       | Yes           | **No** | **No**       |
    | Staff management / settings       | Yes           | No     | No           |

Tenant scoping is absolute: every query filters
``tenant_id == clinic.tenant_id`` (and ``clinic_id`` where the table
has one). A cross-tenant id in a tool argument is an error, never a
result.

Result caps: 10 rows inline; the reply ends with where to see the
rest ("عرض الكل في صفحة الحجوزات"). Dates/times reach the model as
ready-phrased labels with Western digits (the shared formatters) so
the model only repeats labels verbatim.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import func, select

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.booking_validation import clinic_now
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicService,
    Doctor,
    Patient,
)
from app.modules.ai.agents.clinic.tools._shared import (
    _StrictArgs,
    _fold_arabic,
    _money,
    _strip_clitic,
    _word_arms,
    as_utc_aware,
    format_date_label,
    format_datetime_label,
    format_time_label,
)
from app.modules.conversations.models import Conversation, Message
from app.modules.customers.models import Customer

#: Every staff role the dashboard knows. ``admin`` is the platform
#: admin (``DashboardAuth.role_code == "admin"``); the clinic roles are
#: owner / manager / reception.
STAFF_ROLES = ("admin", "owner", "manager", "reception")

#: Rows shown inline per tool result (DESIGN.md §3.4).
MAX_ROWS = 10

#: Arabic-Indic digits folded to Western digits before digit
#: extraction (same table as grounding.py): a phone typed as
#: ٠٥٥... must match the stored 055... row.
_ARABIC_INDIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _digits_only(value: str) -> str:
    """ASCII digits of ``value``, folding Arabic-Indic digits first."""
    folded = str(value).translate(_ARABIC_INDIC_DIGITS)
    return "".join(ch for ch in folded if "0" <= ch <= "9")

_ARABIC_RELATIVE_DAYS = {
    "today": 0,
    "tomorrow": 1,
    "النهارده": 0,
    "اليوم": 0,
    "بكره": 1,
    "بكرة": 1,
    "غدا": 1,
    "غداً": 1,
}

#: Arabic weekday names, Monday = 0 (same order as ``_ARABIC_WEEKDAYS``).
_WEEKDAY_NAMES = (
    "الاثنين",
    "الثلاثاء",
    "الاربعاء",
    "الخميس",
    "الجمعة",
    "السبت",
    "الاحد",
)


@dataclass
class StaffContext:
    """Server-bound context every assistant tool call runs in.

    The staff member's identity and role come from the server (the
    dashboard Bearer token), never from the model — a tool never trusts
    a role or tenant id the model invented.
    """

    session: object  # AsyncSession
    tenant_id: uuid.UUID
    clinic: Clinic
    user_id: uuid.UUID
    role: str  # "admin" | "owner" | "manager" | "reception"

    @property
    def show_prices(self) -> bool:
        return bool(self.clinic.show_prices)


def _clinic_now(ctx: StaffContext) -> datetime:
    """Now in the clinic's timezone (weekday/schedule are the clinic's)."""
    return clinic_now(ctx.clinic.timezone)


def _parse_day(value: str, *, now: datetime) -> date:
    """Parse a day: ISO date, or a relative word (today/tomorrow/بكره...)."""
    raw = (value or "").strip().lower()
    if raw in _ARABIC_RELATIVE_DAYS:
        return (now + timedelta(days=_ARABIC_RELATIVE_DAYS[raw])).date()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise DomainError(f"date not understood: {value!r} (use YYYY-MM-DD)") from exc


def _day_range(day: date, timezone: str) -> tuple[datetime, datetime]:
    """(start, end) of one clinic-local day, as aware UTC datetimes."""
    tz = ZoneInfo(timezone or "Asia/Riyadh")
    start_local = datetime(day.year, day.month, day.day, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(ZoneInfo("UTC")), end_local.astimezone(ZoneInfo("UTC"))


def _time_label_hhmm(value: str) -> str:
    """A stored "HH:MM" working-hours time as a spoken label ("9:00 ص")."""
    try:
        hour, minute = (int(part) for part in value.split(":")[:2])
    except (ValueError, AttributeError):
        return value
    hour12 = hour % 12 or 12
    suffix = "ص" if hour < 12 else "م"
    return f"{hour12}:{minute:02d} {suffix}"


def _working_hours_labels(hours: list) -> list[str]:
    """Working-hours JSON -> one spoken line per day ("السبت: 9:00 ص – 5:00 م")."""
    lines = []
    for entry in hours or []:
        if not isinstance(entry, dict):
            continue
        weekday = entry.get("weekday")
        if not isinstance(weekday, int) or not 0 <= weekday <= 6:
            continue
        open_at = entry.get("open")
        close_at = entry.get("close")
        if open_at and close_at:
            lines.append(
                f"{_WEEKDAY_NAMES[weekday]}: {_time_label_hhmm(str(open_at))} – "
                f"{_time_label_hhmm(str(close_at))}"
            )
    return lines


def _local(moment, timezone: str):
    """An aware (or naive-read-as-UTC) datetime in the clinic's timezone."""
    aware = as_utc_aware(moment)
    if aware is None:
        return None
    try:
        return aware.astimezone(ZoneInfo(timezone or "Asia/Riyadh"))
    except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
        return aware


def _appointment_row(ctx: StaffContext, appt: Appointment) -> dict:
    """One appointment as tool facts (labels, never raw ISO, for the model)."""
    starts_at = _local(appt.starts_at, ctx.clinic.timezone)
    row: dict = {
        "patient_name": appt.patient_name,
        "patient_phone": appt.patient_phone,
        "service_name": appt.service_name,
        "doctor_name": appt.doctor_name,
        "status": appt.status,
    }
    if starts_at is not None:
        row["date_label"] = format_date_label(starts_at)
        row["time_label"] = format_time_label(starts_at)
        row["label"] = format_datetime_label(starts_at)
    elif appt.preferred_time:
        row["preferred_time"] = appt.preferred_time
    if ctx.show_prices and appt.price is not None:
        row["price"] = _money(appt.price)
        row["currency"] = ctx.clinic.currency
    return row


def _query_words(query: str) -> list[str]:
    """Folded, de-duplicated content words of a search query."""
    words = []
    for raw in _fold_arabic(query).split():
        stem = _strip_clitic(raw)
        if stem and stem not in words:
            words.append(stem)
    return words[:8]


def _match_score(words: list[str], haystack_folded: str) -> int:
    """How many query words match the (folded) text, by any arm."""
    score = 0
    for word in words:
        if any(arm in haystack_folded for arm in _word_arms(word)):
            score += 1
    return score


async def _load_doctors(ctx: StaffContext) -> list[Doctor]:
    rows = (
        await ctx.session.execute(
            select(Doctor).where(
                Doctor.tenant_id == ctx.tenant_id,
                Doctor.clinic_id == ctx.clinic.id,
                Doctor.is_active.is_(True),
            )
        )
    ).scalars().all()
    return list(rows)


# ---------------------------------------------------------------------------
# Tool 1 — get_clinic_data: static clinic facts
# ---------------------------------------------------------------------------


class GetClinicDataArgs(_StrictArgs):
    """Static clinic facts — services, prices, doctors, profile."""

    section: str = Field(
        min_length=1,
        max_length=32,
        description="profile | services | service_details | doctors",
    )
    name: str | None = Field(
        default=None,
        max_length=500,
        description="service name, for section=service_details",
    )


async def _get_clinic_data(
    ctx: StaffContext, *, section: str, name: str | None = None
) -> dict:
    """Static clinic facts, by section."""
    clinic = ctx.clinic
    if section == "profile":
        return {
            "name": clinic.name,
            "specialty": clinic.specialty,
            "timezone": clinic.timezone,
            "currency": clinic.currency,
            "country": clinic.country,
            "working_hours": _working_hours_labels(clinic.working_hours or []),
            "branches": clinic.branches or [],
            "insurance": clinic.insurance or [],
            "payment_methods": clinic.payment_methods or [],
            "policies": clinic.policies or {},
        }
    if section == "services":
        rows = (
            await ctx.session.execute(
                select(ClinicService).where(
                    ClinicService.tenant_id == ctx.tenant_id,
                    ClinicService.clinic_id == clinic.id,
                    ClinicService.is_active.is_(True),
                )
            )
        ).scalars().all()
        doctors = await _load_doctors(ctx)
        by_id = {str(d.id): d.name for d in doctors}
        all_names = [d.name for d in doctors]
        items = []
        for service in rows:
            item: dict = {
                "name": service.name,
                "duration_minutes": service.duration_minutes,
            }
            if ctx.show_prices:
                item["price"] = _money(service.price)
                item["currency"] = clinic.currency
            # Empty doctor_ids = every active doctor offers the service.
            ids = service.doctor_ids or []
            item["doctors"] = (
                [by_id.get(str(i)) for i in ids if by_id.get(str(i))]
                if ids
                else list(all_names)
            )
            items.append(item)
        return {"total_services": len(items), "services": items}
    if section == "service_details":
        if not (name or "").strip():
            raise DomainError("service_details needs a service name")
        words = _query_words(name)
        rows = (
            await ctx.session.execute(
                select(ClinicService).where(
                    ClinicService.tenant_id == ctx.tenant_id,
                    ClinicService.clinic_id == clinic.id,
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
        if not scored:
            return {
                "found": False,
                "total_matches": 0,
                "note": "لا توجد خدمة بهذا الاسم في سجلات العيادة.",
            }
        service = scored[0][1]
        doctors = await _load_doctors(ctx)
        by_id = {str(d.id): d.name for d in doctors}
        ids = service.doctor_ids or []
        doctor_names = (
            [by_id.get(str(i)) for i in ids if by_id.get(str(i))]
            if ids
            else [d.name for d in doctors]
        )
        result: dict = {
            "found": True,
            "name": service.name,
            "description": service.description,
            "duration_minutes": service.duration_minutes,
            "doctors": doctor_names,
            "prep_instructions": service.prep_instructions,
            "aftercare": service.aftercare,
        }
        if ctx.show_prices:
            result["price"] = _money(service.price)
            result["currency"] = clinic.currency
        return result
    if section == "doctors":
        doctors = await _load_doctors(ctx)
        items = []
        for doctor in doctors:
            items.append(
                {
                    "name": doctor.name,
                    "title": doctor.title,
                    "specialty": doctor.specialty,
                    "working_hours": _working_hours_labels(doctor.working_hours or []),
                    "days_off": doctor.days_off or [],
                }
            )
        return {"total_doctors": len(items), "doctors": items}
    raise DomainError(f"unknown section: {section!r} (profile | services | service_details | doctors)")


# ---------------------------------------------------------------------------
# Tool 2 — query_appointments: the schedule
# ---------------------------------------------------------------------------


class QueryAppointmentsArgs(_StrictArgs):
    """Appointments — today's schedule by default, or a filtered search."""

    date: str | None = Field(default=None, max_length=32, description="YYYY-MM-DD or today/tomorrow/بكره")
    date_from: str | None = Field(default=None, max_length=32)
    date_to: str | None = Field(default=None, max_length=32)
    patient: str | None = Field(default=None, max_length=255, description="patient name or phone")
    doctor: str | None = Field(default=None, max_length=255, description="doctor name")
    service: str | None = Field(default=None, max_length=255, description="service name")
    status: str | None = Field(
        default=None, max_length=31,
        description="requested | confirmed | cancelled | completed | no_show",
    )
    limit: int = Field(default=MAX_ROWS, ge=1, le=25)


async def _query_appointments(
    ctx: StaffContext,
    *,
    date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    patient: str | None = None,
    doctor: str | None = None,
    service: str | None = None,
    status: str | None = None,
    limit: int = MAX_ROWS,
) -> dict:
    """Today's schedule by default; or search by patient/doctor/service/date/status."""
    now = _clinic_now(ctx)
    if date_from or date_to:
        start_day = _parse_day(date_from, now=now) if date_from else now.date()
        end_day = _parse_day(date_to, now=now) if date_to else start_day
        start, end = _day_range(start_day, ctx.clinic.timezone)
        end = _day_range(end_day, ctx.clinic.timezone)[1]
        range_label = (
            f"{format_date_label(datetime.combine(start_day, datetime.min.time(), tzinfo=ZoneInfo(ctx.clinic.timezone)))}"
            f" – {format_date_label(datetime.combine(end_day, datetime.min.time(), tzinfo=ZoneInfo(ctx.clinic.timezone)))}"
            if end_day != start_day
            else format_date_label(datetime.combine(start_day, datetime.min.time(), tzinfo=ZoneInfo(ctx.clinic.timezone)))
        )
    else:
        day = _parse_day(date, now=now) if date else now.date()
        start, end = _day_range(day, ctx.clinic.timezone)
        tz = ZoneInfo(ctx.clinic.timezone or "Asia/Riyadh")
        range_label = format_date_label(datetime.combine(day, datetime.min.time(), tzinfo=tz))

    stmt = select(Appointment).where(
        Appointment.tenant_id == ctx.tenant_id,
        Appointment.clinic_id == ctx.clinic.id,
        Appointment.starts_at.is_not(None),
        Appointment.starts_at >= start,
        Appointment.starts_at < end,
    )
    if status:
        if status not in ("requested", "confirmed", "cancelled", "completed", "no_show"):
            raise DomainError(f"unknown status: {status!r}")
        stmt = stmt.where(Appointment.status == status)
    rows = (await ctx.session.execute(stmt.order_by(Appointment.starts_at))).scalars().all()

    # Name filters are folded-Arabic matches, in Python (same machinery
    # as the service search — no pg_trgm here).
    def _name_matches(value: str | None, query: str) -> bool:
        if not value:
            return False
        words = _query_words(query)
        haystack = _fold_arabic(value)
        return bool(words) and _match_score(words, haystack) > 0

    if patient:
        digits = _digits_only(patient)
        rows = [
            r
            for r in rows
            if _name_matches(r.patient_name, patient)
            or (digits and len(digits) >= 7 and digits in _digits_only(r.patient_phone or ""))
        ]
    if doctor:
        rows = [r for r in rows if _name_matches(r.doctor_name, doctor)]
    if service:
        rows = [r for r in rows if _name_matches(r.service_name, service)]

    total = len(rows)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1

    # Graduated fallback (v1, limited): when a filtered query finds
    # nothing, the day total is real data the model may quote — e.g.
    # "no appointments tomorrow for Dr. Sara — there are 3 that day".
    day_total = None
    if total == 0 and (patient or doctor or service or status):
        day_total = (
            await ctx.session.execute(
                select(func.count()).select_from(Appointment).where(
                    Appointment.tenant_id == ctx.tenant_id,
                    Appointment.clinic_id == ctx.clinic.id,
                    Appointment.starts_at.is_not(None),
                    Appointment.starts_at >= start,
                    Appointment.starts_at < end,
                )
            )
        ).scalar_one()

    result: dict = {
        "range_label": range_label,
        "total": total,
        "counts_by_status": counts,
        "appointments": [_appointment_row(ctx, r) for r in rows[:limit]],
    }
    if total == 0:
        result["note"] = "لا توجد حجوزات مطابقة في سجلات العيادة."
    if day_total is not None:
        result["day_total"] = day_total
    if total > limit:
        result["note"] = "عرض الكل في صفحة الحجوزات."
    return result


# ---------------------------------------------------------------------------
# Tool 3 — get_patient: one named patient
# ---------------------------------------------------------------------------


class GetPatientArgs(_StrictArgs):
    """One specific patient — lookup by name or phone, plus history."""

    query: str = Field(min_length=1, max_length=255, description="patient name or phone")


async def _get_patient(ctx: StaffContext, *, query: str) -> dict:
    """Patient lookup by name/phone + appointment history (past + upcoming)."""
    digits = _digits_only(query)
    rows = (
        await ctx.session.execute(
            select(Patient).where(
                Patient.tenant_id == ctx.tenant_id,
                Patient.clinic_id == ctx.clinic.id,
            )
        )
    ).scalars().all()
    words = _query_words(query)
    scored: list[tuple[int, Patient]] = []
    for patient_row in rows:
        score = 0
        if patient_row.name:
            score = max(score, _match_score(words, _fold_arabic(patient_row.name)))
        if digits and len(digits) >= 7:
            row_digits = _digits_only(patient_row.phone or "")
            if digits in row_digits or row_digits in digits:
                score = max(score, 99)
        if score:
            scored.append((score, patient_row))
    scored.sort(key=lambda item: (-item[0], item[1].name or ""))
    if not scored:
        return {"found": False, "total_matches": 0, "note": "لا يوجد مريض بهذا الاسم أو الرقم في سجلات العيادة."}
    patient_row = scored[0][1]
    history_rows = (
        await ctx.session.execute(
            select(Appointment).where(
                Appointment.tenant_id == ctx.tenant_id,
                Appointment.clinic_id == ctx.clinic.id,
                Appointment.patient_phone == patient_row.phone,
            ).order_by(Appointment.starts_at.desc())
        )
    ).scalars().all()
    return {
        "found": True,
        "total_matches": len(scored),
        "name": patient_row.name,
        "phone": patient_row.phone,
        "visits": patient_row.visits,
        "last_visit_label": (
            format_date_label(_local(patient_row.last_visit, ctx.clinic.timezone))
            if patient_row.last_visit
            else None
        ),
        "appointments": [_appointment_row(ctx, r) for r in history_rows[:MAX_ROWS]],
    }


# ---------------------------------------------------------------------------
# Tool 4 — get_clinic_overview: inbox / reports
# ---------------------------------------------------------------------------


class GetClinicOverviewArgs(_StrictArgs):
    """The clinic's current state — inbox, reports, or both."""

    section: str = Field(
        min_length=1,
        max_length=16,
        description="inbox | reports | both",
    )


async def _inbox_section(ctx: StaffContext) -> dict:
    """Conversations open / waiting for a human, with last-message preview + age."""
    conv_rows = (
        await ctx.session.execute(
            select(Conversation).where(
                Conversation.tenant_id == ctx.tenant_id,
                Conversation.status.in_(("open", "waiting_human")),
            ).order_by(Conversation.last_message_at.desc().nullslast()).limit(MAX_ROWS)
        )
    ).scalars().all()
    counts = (
        await ctx.session.execute(
            select(Conversation.status, func.count()).where(
                Conversation.tenant_id == ctx.tenant_id,
                Conversation.status.in_(("open", "waiting_human")),
            ).group_by(Conversation.status)
        )
    ).all()
    count_map = {s: int(n) for s, n in counts}
    items = []
    if conv_rows:
        conv_ids = [c.id for c in conv_rows]
        msg_rows = (
            await ctx.session.execute(
                select(Message).where(
                    Message.tenant_id == ctx.tenant_id,
                    Message.conversation_id.in_(conv_ids),
                ).order_by(Message.created_at.desc())
            )
        ).scalars().all()
        latest: dict = {}
        for msg in msg_rows:
            latest.setdefault(msg.conversation_id, msg)
        customer_ids = {c.customer_id for c in conv_rows if c.customer_id}
        customers = {}
        if customer_ids:
            cust_rows = (
                await ctx.session.execute(
                    select(Customer).where(Customer.id.in_(customer_ids))
                )
            ).scalars().all()
            customers = {c.id: c for c in cust_rows}
        now = _clinic_now(ctx)
        for conv in conv_rows:
            last = latest.get(conv.id)
            last_at = _local(conv.last_message_at, ctx.clinic.timezone)
            item: dict = {
                "channel": conv.channel,
                "status": conv.status,
                "customer_name": (customers.get(conv.customer_id).name if conv.customer_id and customers.get(conv.customer_id) else None),
                "last_message_preview": (last.body or "")[:120] if last and last.body else None,
            }
            if last_at is not None:
                item["last_message_label"] = format_datetime_label(last_at)
                age_hours = max(0, int((now - last_at).total_seconds() // 3600))
                item["age_hours"] = age_hours
            items.append(item)
    return {
        "open_conversations": count_map.get("open", 0),
        "waiting_human": count_map.get("waiting_human", 0),
        "conversations": items,
    }


async def _reports_section(ctx: StaffContext) -> dict:
    """Booking counts by status, no-show counts, today's totals. No revenue in v1."""
    status_rows = (
        await ctx.session.execute(
            select(Appointment.status, func.count()).where(
                Appointment.tenant_id == ctx.tenant_id,
                Appointment.clinic_id == ctx.clinic.id,
            ).group_by(Appointment.status)
        )
    ).all()
    counts = {s: int(n) for s, n in status_rows}
    now = _clinic_now(ctx)
    start, end = _day_range(now.date(), ctx.clinic.timezone)
    today_rows = (
        await ctx.session.execute(
            select(Appointment.status, func.count()).where(
                Appointment.tenant_id == ctx.tenant_id,
                Appointment.clinic_id == ctx.clinic.id,
                Appointment.starts_at.is_not(None),
                Appointment.starts_at >= start,
                Appointment.starts_at < end,
            ).group_by(Appointment.status)
        )
    ).all()
    today_counts = {s: int(n) for s, n in today_rows}
    patient_total = (
        await ctx.session.execute(
            select(func.count()).select_from(Patient).where(
                Patient.tenant_id == ctx.tenant_id,
                Patient.clinic_id == ctx.clinic.id,
            )
        )
    ).scalar_one()
    tz = ZoneInfo(ctx.clinic.timezone or "Asia/Riyadh")
    return {
        "today_label": format_date_label(now),
        "total_appointments": sum(counts.values()),
        "counts_by_status": counts,
        "no_show_count": counts.get("no_show", 0),
        "today_total": sum(today_counts.values()),
        "today_counts_by_status": today_counts,
        "total_patients": patient_total,
    }


async def _get_clinic_overview(ctx: StaffContext, *, section: str) -> dict:
    """The clinic's current state — inbox, reports, or both."""
    if section == "inbox":
        return await _inbox_section(ctx)
    if section == "reports":
        return await _reports_section(ctx)
    if section == "both":
        return {
            "inbox": await _inbox_section(ctx),
            "reports": await _reports_section(ctx),
        }
    raise DomainError(f"unknown section: {section!r} (inbox | reports | both)")


# ---------------------------------------------------------------------------
# Registry — the closed tool vocabulary (four tools, all read-only, low risk)
# ---------------------------------------------------------------------------


@dataclass
class AssistantToolSpec:
    name: str
    description: str
    parameters: dict
    handler: object  # async callable(ctx, **args) -> dict
    allowed_roles: frozenset = frozenset(STAFF_ROLES)


def _strip_titles(schema: dict) -> dict:
    """Drop pydantic's per-field ``title`` keys (prompt bloat, same as the patient agent)."""
    out: dict = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if isinstance(value, dict):
            out[key] = _strip_titles(value)
        elif isinstance(value, list):
            out[key] = [
                _strip_titles(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            out[key] = value
    return out


def _spec(name: str, description: str, args_model, handler, *, allowed_roles=frozenset(STAFF_ROLES)) -> AssistantToolSpec:
    schema = _strip_titles(args_model.model_json_schema())
    schema["additionalProperties"] = False
    return AssistantToolSpec(
        name=name,
        description=description,
        parameters=schema,
        handler=handler,
        allowed_roles=frozenset(allowed_roles),
    )


TOOLS: dict[str, AssistantToolSpec] = {}


def _register(spec: AssistantToolSpec) -> None:
    TOOLS[spec.name] = spec


_register(
    _spec(
        "get_clinic_data",
        "Static clinic facts — use for any question about what the clinic offers, what something costs, or who works when. Sections: profile (name, hours, address, policies), services (all services with price and duration and which doctors offer each), service_details (one service by name: description, duration, price, doctors, prep/aftercare), doctors (doctors with working hours and days off).",
        GetClinicDataArgs,
        _get_clinic_data,
    )
)
_register(
    _spec(
        "query_appointments",
        "Appointments — use for any question about bookings, today's schedule, or who is coming when. Today's schedule by default; or search by patient name/phone, doctor, service, date or date-range, or status. Returns time, patient, service, doctor, status, and counts by status.",
        QueryAppointmentsArgs,
        _query_appointments,
    )
)
_register(
    _spec(
        "get_patient",
        "One specific patient — use only when the question is about a named patient. Patient lookup by name or phone, with appointment history (past and upcoming).",
        GetPatientArgs,
        _get_patient,
    )
)
_register(
    _spec(
        "get_clinic_overview",
        "The clinic's current state — use for 'what needs attention' and 'how are we doing' questions. Sections: inbox (conversations open or waiting for a human, with last-message preview and age), reports (booking counts by status, no-show counts, today's totals; no revenue in v1), both.",
        GetClinicOverviewArgs,
        _get_clinic_overview,
    )
)


def tool_schemas() -> list[dict]:
    """JSON schemas for the model client — the four tools, nothing else."""
    return [
        {"type": "function", "function": {"name": spec.name, "description": spec.description, "parameters": spec.parameters}}
        for spec in TOOLS.values()
    ]


async def dispatch(ctx: StaffContext, name: str, arguments: dict) -> dict:
    """Validate and run one tool call; normalize to {status, result|error}.

    Role refusal happens BEFORE any data is read: a tool the caller's
    role may not use is an error, and the handler never runs — the
    model literally cannot leak what it never saw. Unknown tools (a
    model inventing ``book_appointment``) get an error, never a booking.
    All four v1 tools are read-only, so dispatch never writes.
    """
    from pydantic import ValidationError as PydanticValidationError

    spec = TOOLS.get(name)
    if spec is None:
        return {"status": "error", "error": f"unknown tool: {name}"}
    if ctx.role not in spec.allowed_roles:
        return {"status": "error", "error": f"tool {name} is not available for role {ctx.role}"}
    args_model = {
        "get_clinic_data": GetClinicDataArgs,
        "query_appointments": QueryAppointmentsArgs,
        "get_patient": GetPatientArgs,
        "get_clinic_overview": GetClinicOverviewArgs,
    }.get(name)
    if args_model is None:
        # A test-only tool registered without an Args model: its handler
        # receives the raw arguments (still role-checked above).
        try:
            result = await spec.handler(ctx, **(arguments or {}))
            return {"status": "ok", "result": result}
        except DomainError as exc:
            return {"status": "error", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 — a tool failure must not fail the turn
            return {"status": "error", "error": f"{name} failed: {exc}"}
    try:
        args = args_model.model_validate(arguments or {})
    except PydanticValidationError as exc:
        return {"status": "error", "error": f"invalid arguments for {name}: {exc.errors()}"}
    try:
        result = await spec.handler(ctx, **args.model_dump())
        return {"status": "ok", "result": result}
    except DomainError as exc:
        return {"status": "error", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — a tool failure must not fail the turn
        return {"status": "error", "error": f"{name} failed: {exc}"}
