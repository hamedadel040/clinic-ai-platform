"""Appointment tools: slots, booking, cancel, reschedule, requests, waitlist.

The clinic agent's mutations (AGENT-CLINIC-PLAN.md §2): booking is the
one mutation this agent is allowed, unlike the store agent. Every other
rule from the store discipline still applies — the server computes the
facts, the model only repeats them:

* Slot availability is computed SERVER-SIDE from working hours +
  per-doctor hours/days off + existing appointments. Status vocabulary:
  متاح / محجوز / أقرب بديل. The model never derives scarcity itself.
* ``book_appointment`` uses the service's ``duration_minutes`` (never a
  hard-coded 30).
* Dates/times reach the model as ready-phrased labels with Western
  digits (``_slot_label``) — ISO dates are not quotable facts.
* Cancel/reschedule look the appointment up BY PHONE (the conversation's
  identity). The patient is never asked for an appointment number.
* A booking REQUEST (no live slots) is never presented as a confirmed
  appointment.
"""

from __future__ import annotations

import hashlib
import struct
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.errors import DomainError, NotFoundError
from app.modules.ai.agents.clinic.models import (
    Appointment,
    ClinicService,
    Doctor,
    Patient,
    WaitlistEntry,
)
from app.modules.ai.agents.clinic.tools._shared import (
    _StrictArgs,
    _money,
    ToolContext,
    as_utc_aware,
    format_date_label,
    format_datetime_label,
)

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

# Slot vocabulary the model quotes (server-computed, never model-derived).
SLOT_AVAILABLE = "متاح"


def _clinic_now(ctx: ToolContext) -> datetime:
    """Now in the clinic's timezone (weekday/slots are the clinic's, not UTC's)."""
    try:
        tz = ZoneInfo(ctx.clinic.timezone or "Asia/Riyadh")
    except Exception:
        tz = ZoneInfo("Asia/Riyadh")
    return datetime.now(tz)


def _parse_day(value: str, *, now: datetime) -> date:
    """Parse a day: ISO date, or a relative word (today/tomorrow/بكره...)."""
    raw = (value or "").strip().lower()
    if raw in _ARABIC_RELATIVE_DAYS:
        return (now + timedelta(days=_ARABIC_RELATIVE_DAYS[raw])).date()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise DomainError(f"date not understood: {value!r} (use YYYY-MM-DD)") from exc


def _parse_starts_at(value: str, *, now: datetime) -> datetime:
    """Parse an ISO datetime (with timezone) into an aware datetime."""
    raw = (value or "").strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DomainError(f"starts_at not understood: {value!r} (use ISO datetime)") from exc
    if parsed.tzinfo is None:
        try:
            tz = ZoneInfo(now.tzinfo.key if hasattr(now.tzinfo, "key") else "Asia/Riyadh")
        except Exception:
            tz = ZoneInfo("Asia/Riyadh")
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def _hours_for_day(hours: list, day: date) -> tuple[time, time] | None:
    """(open, close) for a weekday from a working-hours list, or None if closed."""
    for entry in hours or []:
        if int(entry.get("weekday", -1)) == day.weekday():
            try:
                open_at = time.fromisoformat(str(entry["open"]))
                close_at = time.fromisoformat(str(entry["close"]))
            except (KeyError, ValueError):
                return None
            return open_at, close_at
    return None


async def _load_doctors(ctx: ToolContext) -> list[Doctor]:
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


async def _busy_intervals(
    ctx: ToolContext, *, day: date, doctor_id: uuid.UUID | None
) -> list[tuple[datetime, datetime]]:
    """Confirmed/requested appointments occupying ``day`` (optionally one doctor)."""
    day_start = datetime.combine(day, time.min, tzinfo=UTC)
    day_end = datetime.combine(day, time.max, tzinfo=UTC)
    query = select(Appointment).where(
        Appointment.tenant_id == ctx.tenant_id,
        Appointment.clinic_id == ctx.clinic.id,
        Appointment.status.in_(("confirmed", "requested")),
        Appointment.starts_at.is_not(None),
        Appointment.starts_at >= day_start,
        Appointment.starts_at <= day_end,
    )
    if doctor_id is not None:
        query = query.where(Appointment.doctor_id == doctor_id)
    rows = (await ctx.session.execute(query)).scalars().all()
    return [
        (as_utc_aware(r.starts_at), as_utc_aware(r.ends_at))
        for r in rows
        if r.starts_at and r.ends_at
    ]


def _slot_free(starts: datetime, ends: datetime, busy: list[tuple[datetime, datetime]]) -> bool:
    return all(not (starts < busy_end and ends > busy_start) for busy_start, busy_end in busy)


async def _acquire_slot_lock(
    ctx: ToolContext, *, doctor_id: uuid.UUID, day: date
) -> None:
    """Serialize concurrent bookings for one doctor+day (Postgres only).

    The availability check and the insert are two statements: without a
    lock, two turns can both see a slot free and both book it. The lock
    is transaction-scoped (`pg_advisory_xact_lock`) — it serializes
    every book/reschedule for this doctor+day inside the turn's
    transaction, and releases on commit/rollback. On SQLite (tests) the
    function does not exist — the attempt is swallowed and the partial
    unique index on appointments is the backstop instead.
    """
    from sqlalchemy import text

    key = struct.unpack(
        ">q",
        hashlib.sha256(f"{ctx.tenant_id}:{ctx.clinic.id}:{doctor_id}:{day}".encode()).digest()[:8],
    )[0]
    try:
        await ctx.session.execute(
            text("SELECT pg_advisory_xact_lock(:key)").bindparams(key=key)
        )
    except Exception:  # noqa: BLE001 — lock is best-effort (SQLite has no such function)
        return


def _slot_within_hours(
    ctx: ToolContext, *, doctor: Doctor, starts: datetime, ends: datetime
) -> bool:
    """True when [starts, ends] sits inside the doctor's working hours.

    A model that invents a time must not book outside hours or on a day
    off: slot generation respects hours, but a direct book call does
    not — this is the check that closes that hole. Times are compared in
    the CLINIC's timezone: `starts` may arrive as UTC (the model quotes
    ISO datetimes), while working hours are clinic-local.
    """
    try:
        tz = ZoneInfo(ctx.clinic.timezone or "Asia/Riyadh")
    except Exception:  # noqa: BLE001 — a bad tz string degrades to Riyadh
        tz = ZoneInfo("Asia/Riyadh")
    local_start = starts.astimezone(tz)
    local_end = ends.astimezone(tz)
    if local_start.date().isoformat() in (doctor.days_off or []):
        return False
    hours = _hours_for_day(doctor.working_hours or [], local_start.date()) or _hours_for_day(
        ctx.clinic.working_hours or [], local_start.date()
    )
    if hours is None:
        return False
    open_at, close_at = hours
    return local_start.time() >= open_at and local_end.time() <= close_at


async def _upsert_patient(ctx: ToolContext, patient_name: str | None) -> None:
    """Ensure the Patient row exists (and carries the name we know)."""
    row = (
        await ctx.session.execute(
            select(Patient).where(
                Patient.tenant_id == ctx.tenant_id,
                Patient.phone == ctx.patient_phone,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        ctx.session.add(
            Patient(
                tenant_id=ctx.tenant_id,
                clinic_id=ctx.clinic.id,
                phone=ctx.patient_phone,
                name=patient_name,
            )
        )
    elif patient_name and row.name != patient_name:
        row.name = patient_name


async def _free_slots_for_day(
    ctx: ToolContext,
    *,
    day: date,
    duration_minutes: int,
    doctor: Doctor | None,
    doctors: list[Doctor],
    # A full working day at 30-minute steps is 24 slots (09:00-21:00).
    # The old cap of 8 truncated the day: a 60-minute service only ever
    # showed 09:00-16:00, so the model told a live patient that 17:00
    # was "taken" and that 19:00 "doesn't exist" — both were free
    # (live test run 3, 2026-12-05). The cap must cover the whole day,
    # or the list lies by omission.
    limit: int = 24,
) -> list[dict]:
    """Free slots for one day, earliest first (labels ready to quote)."""
    now = _clinic_now(ctx)
    tz = now.tzinfo
    slots: list[dict] = []
    candidates = [doctor] if doctor is not None else doctors
    for candidate in candidates:
        if day.isoformat() in (candidate.days_off or []):
            continue
        hours = _hours_for_day(candidate.working_hours or [], day) or _hours_for_day(
            ctx.clinic.working_hours or [], day
        )
        if hours is None:
            continue
        open_at, close_at = hours
        busy = await _busy_intervals(ctx, day=day, doctor_id=candidate.id)
        cursor = datetime.combine(day, open_at, tzinfo=tz)
        close = datetime.combine(day, close_at, tzinfo=tz)
        step = timedelta(minutes=duration_minutes)
        while cursor + step <= close and len(slots) < limit:
            ends = cursor + step
            if ends > now and _slot_free(cursor, ends, busy):
                slots.append(
                    {
                        # Clinic-LOCAL ISO (with offset), not UTC: the
                        # model reads the hour straight out of this
                        # string, and a UTC "14:00" made it tell a live
                        # patient their 17:00 appointment was at "2 PM"
                        # (live test run 4, 2026-12-05). The label says
                        # the same time in words; the two must agree.
                        "starts_at": cursor.isoformat(),
                        "label": format_datetime_label(cursor),
                        "doctor_id": str(candidate.id),
                        "doctor_name": candidate.name,
                        "status": SLOT_AVAILABLE,
                    }
                )
            cursor += step
        if len(slots) >= limit:
            break
    slots.sort(key=lambda s: s["starts_at"])
    return slots[:limit]


def _appointment_view(ctx: ToolContext, appt: Appointment) -> dict:
    """One appointment as tool facts (labels, never raw ISO, for the model)."""
    starts_at = as_utc_aware(appt.starts_at)
    view: dict = {
        "appointment_id": str(appt.id),
        "service_name": appt.service_name,
        "doctor_name": appt.doctor_name,
        "status": appt.status,
    }
    if starts_at is not None:
        # Clinic-LOCAL time everywhere the model can see it. The old
        # code returned the UTC hour ("14:00") and formatted the label
        # from the UTC moment too, so the model told a live patient their
        # 17:00 appointment was at "2 PM" (live test run 4). Storage
        # stays UTC; only the model-facing rendering is local.
        try:
            local = starts_at.astimezone(ZoneInfo(ctx.clinic.timezone or "Asia/Riyadh"))
        except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
            local = starts_at
        view["starts_at"] = local.isoformat()
        view["label"] = format_datetime_label(local)
    elif appt.preferred_time:
        view["preferred_time"] = appt.preferred_time
    if ctx.show_prices and appt.price is not None:
        view["price"] = _money(appt.price)
        view["currency"] = ctx.clinic.currency
    return view


# ---------------------------------------------------------------- slots


class GetFreeSlotsArgs(_StrictArgs):
    """Free slots for a day (or the next days with slots)."""

    date: str | None = Field(default=None, description="YYYY-MM-DD, today, tomorrow, بكره...")
    doctor_id: str | None = Field(default=None)
    service_id: str | None = Field(default=None, description="Duration comes from the service")
    days: int = Field(default=1, ge=1, le=3)


async def _get_free_slots(
    ctx: ToolContext,
    *,
    date: str | None = None,
    doctor_id: str | None = None,
    service_id: str | None = None,
    days: int = 1,
) -> dict:
    """Real free slots for a day, or the next days that have slots."""
    now = _clinic_now(ctx)
    start_day = _parse_day(date, now=now) if date else now.date()
    duration = 30
    service_name = None
    if service_id:
        try:
            service = (
                await ctx.session.execute(
                    select(ClinicService).where(
                        ClinicService.tenant_id == ctx.tenant_id,
                        ClinicService.id == uuid.UUID(service_id),
                    )
                )
            ).scalar_one_or_none()
        except ValueError as exc:
            raise DomainError("service_id is not a valid uuid") from exc
        if service is not None:
            duration = service.duration_minutes
            service_name = service.name
    doctor = None
    doctors = await _load_doctors(ctx)
    if doctor_id:
        try:
            doctor_uuid = uuid.UUID(doctor_id)
        except ValueError as exc:
            raise DomainError("doctor_id is not a valid uuid") from exc
        doctor = next((d for d in doctors if d.id == doctor_uuid), None)
        if doctor is None:
            raise NotFoundError("doctor not found")

    days_out: list[dict] = []
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        slots = await _free_slots_for_day(
            ctx, day=day, duration_minutes=duration, doctor=doctor, doctors=doctors
        )
        if slots:
            days_out.append(
                {
                    "date": day.isoformat(),
                    "label": format_date_label(day),
                    "slots": slots,
                }
            )
    result: dict = {"days": days_out}
    if service_name:
        result["service_name"] = service_name
    if not days_out:
        result["note"] = "مفيش مواعيد متاحة في الأيام دي — اعرض طلب حجز أو قائمة الانتظار."
    # The booking being collected, server-side: the next turn sees which
    # service/doctor/day the patient was looking at and doesn't re-ask
    # for them. Cleared by book_appointment (or replaced by a new query).
    if service_id:
        from app.modules.ai.agents.clinic.state import set_pending_booking

        await set_pending_booking(
            ctx.session,
            ctx.tenant_id,
            ctx.conversation_id,
            {
                "service_id": service_id,
                "doctor_id": str(doctor.id) if doctor is not None else None,
                "date": start_day.isoformat(),
            },
        )
    return result


# ---------------------------------------------------------------- booking


class BookAppointmentArgs(_StrictArgs):
    """Book a confirmed appointment. Collect name+service+time first."""

    patient_name: str = Field(min_length=1, max_length=255)
    service_id: str = Field(min_length=1, max_length=64)
    starts_at: str = Field(min_length=1, description="ISO datetime of the slot")
    doctor_id: str | None = Field(default=None)
    notes: str | None = Field(default=None, max_length=1000)


async def _slot_taken(
    ctx: ToolContext,
    starts: datetime,
    ends: datetime,
    service: ClinicService,
    doctor: Doctor | None,
    doctors: list[Doctor],
    *,
    reason: str = "taken",
) -> dict:
    """Slot-taken outcome with the alternatives the tool computed (never invented)."""
    alternatives = await _free_slots_for_day(
        ctx, day=starts.date(), duration_minutes=service.duration_minutes, doctor=doctor, doctors=doctors
    )
    if not alternatives:
        next_days = await _get_free_slots(
            ctx, date=starts.date().isoformat(), service_id=str(service.id), days=3
        )
        alternatives = [s for d in next_days["days"] for s in d["slots"]][:8]
    notes = {
        "taken": "الوقت ده محجوز — البدائل المتاحة هي دي بس.",
        "outside_hours": "الوقت ده بره مواعيد عمل الدكتور — البدائل المتاحة هي دي بس.",
    }
    return {
        "status": "slot_taken",
        "reason": reason,
        "alternatives": alternatives,
        "note": notes.get(reason, notes["taken"]),
    }


async def _book_appointment(
    ctx: ToolContext,
    *,
    patient_name: str,
    service_id: str,
    starts_at: str,
    doctor_id: str | None = None,
    notes: str | None = None,
    # Code-generated idempotency key (booking_flow.commit_draft). The
    # commit looks the key up before inserting, and the unique index on
    # (clinic, idempotency_key) is the hard guarantee — a retried commit
    # converges on the existing appointment instead of booking twice.
    idempotency_key: str | None = None,
) -> dict:
    """Book after an availability check; alternatives when the slot is taken."""
    from app.modules.ai.agents.clinic.jobs import (
        enqueue_booking_confirmation,
        schedule_reminders,
    )
    from app.modules.ai.agents.clinic.state import set_last_appointment, set_pending_booking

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

    now = _clinic_now(ctx)
    starts = _parse_starts_at(starts_at, now=now)
    ends = starts + timedelta(minutes=service.duration_minutes)
    if starts <= now:
        return {"status": "slot_taken", "reason": "past", "note": "الوقت ده عدى — اختار وقت تاني."}

    doctors = await _load_doctors(ctx)
    doctor = None
    if doctor_id:
        try:
            doctor_uuid = uuid.UUID(doctor_id)
        except ValueError as exc:
            raise DomainError("doctor_id is not a valid uuid") from exc
        doctor = next((d for d in doctors if d.id == doctor_uuid), None)
        if doctor is None:
            raise NotFoundError("doctor not found")
        # Serialize bookings for this doctor+day (the race: two turns
        # both see the slot free), then validate the slot is inside the
        # doctor's working hours — a model-invented time must not book
        # outside hours or on a day off.
        await _acquire_slot_lock(ctx, doctor_id=doctor.id, day=starts.date())
        if not _slot_within_hours(ctx, doctor=doctor, starts=starts, ends=ends):
            return await _slot_taken(
                ctx, starts, ends, service, doctor, doctors, reason="outside_hours"
            )
        busy = await _busy_intervals(ctx, day=starts.date(), doctor_id=doctor.id)
        if not _slot_free(starts, ends, busy):
            return await _slot_taken(ctx, starts, ends, service, doctor, doctors)
        chosen = doctor
    else:
        # No doctor requested: take the first doctor actually free then.
        chosen = None
        any_within_hours = False
        for candidate in doctors:
            await _acquire_slot_lock(ctx, doctor_id=candidate.id, day=starts.date())
            if not _slot_within_hours(ctx, doctor=candidate, starts=starts, ends=ends):
                continue
            any_within_hours = True
            candidate_busy = await _busy_intervals(ctx, day=starts.date(), doctor_id=candidate.id)
            if _slot_free(starts, ends, candidate_busy):
                chosen = candidate
                break
        if chosen is None:
            if not any_within_hours:
                return await _slot_taken(
                    ctx, starts, ends, service, None, doctors, reason="outside_hours"
                )
            return await _slot_taken(ctx, starts, ends, service, None, doctors)

    appt = Appointment(
        tenant_id=ctx.tenant_id,
        clinic_id=ctx.clinic.id,
        patient_phone=ctx.patient_phone,
        patient_name=patient_name,
        doctor_id=chosen.id,
        doctor_name=chosen.name,
        service_id=service.id,
        service_name=service.name,
        price=service.price if ctx.show_prices else None,
        starts_at=starts.astimezone(UTC),
        ends_at=ends.astimezone(UTC),
        status="confirmed",
        source="agent",
        notes=notes,
        conversation_id=ctx.conversation_id,
        idempotency_key=idempotency_key,
    )
    # Storage stays UTC (L7 rule): the model-facing rendering is local,
    # but the row holds the UTC instant. SQLite drops the offset on
    # write, so storing a local-aware value would come back as a naive
    # LOCAL wall time and every later as_utc_aware read would be off by
    # the clinic's offset.
    # The insert is the last line of defense against a double booking:
    # the partial unique index on (clinic, doctor, starts_at) fires if
    # another turn slipped through. A savepoint rolls back ONLY this
    # insert (not the turn's earlier tool writes), and the patient gets
    # the fresh alternatives instead of a crash.
    try:
        async with ctx.session.begin_nested():
            ctx.session.add(appt)
            await ctx.session.flush()
    except IntegrityError:
        return await _slot_taken(ctx, starts, ends, service, chosen, doctors)
    await set_last_appointment(ctx.session, ctx.tenant_id, ctx.conversation_id, appt.id)
    await set_pending_booking(ctx.session, ctx.tenant_id, ctx.conversation_id, None)
    await enqueue_booking_confirmation(ctx.session, ctx, appt)
    # Reminders were never scheduled for agent bookings (only the staff
    # path called schedule_reminders) — every confirmed appointment gets
    # its 24h + 2h reminders now.
    await schedule_reminders(ctx.session, ctx, appt)
    await _upsert_patient(ctx, patient_name)

    view = _appointment_view(ctx, appt)
    view["status"] = "confirmed"
    return view


# ---------------------------------------------------------------- propose
# Report §10 items 3–4: the model may PROPOSE a booking change, never
# commit one. These tools validate the proposal exactly the way the
# commit does (service/doctor/slot), then store a draft in the
# conversation state. The patient confirms in the next turn; only then
# does booking_flow.commit_draft run the commit functions above, in
# code, with a code-generated idempotency key.


class ProposeBookingArgs(_StrictArgs):
    """Propose a booking (draft only — the patient must confirm)."""

    patient_name: str = Field(min_length=1, max_length=255)
    service_id: str = Field(min_length=1, max_length=64)
    starts_at: str = Field(min_length=1, description="ISO datetime of the slot")
    doctor_id: str | None = Field(default=None)
    notes: str | None = Field(default=None, max_length=1000)


async def _propose_booking(
    ctx: ToolContext,
    *,
    patient_name: str,
    service_id: str,
    starts_at: str,
    doctor_id: str | None = None,
    notes: str | None = None,
) -> dict:
    """Validate the slot and store a booking draft — no appointment is created."""
    from app.modules.ai.agents.clinic import booking_flow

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

    now = _clinic_now(ctx)
    starts = _parse_starts_at(starts_at, now=now)
    ends = starts + timedelta(minutes=service.duration_minutes)
    if starts <= now:
        return {"status": "slot_taken", "reason": "past", "note": "الوقت ده عدى — اختار وقت تاني."}

    doctors = await _load_doctors(ctx)
    doctor = None
    if doctor_id:
        try:
            doctor_uuid = uuid.UUID(doctor_id)
        except ValueError as exc:
            raise DomainError("doctor_id is not a valid uuid") from exc
        doctor = next((d for d in doctors if d.id == doctor_uuid), None)
        if doctor is None:
            raise NotFoundError("doctor not found")
        if not _slot_within_hours(ctx, doctor=doctor, starts=starts, ends=ends):
            return await _slot_taken(
                ctx, starts, ends, service, doctor, doctors, reason="outside_hours"
            )
        busy = await _busy_intervals(ctx, day=starts.date(), doctor_id=doctor.id)
        if not _slot_free(starts, ends, busy):
            return await _slot_taken(ctx, starts, ends, service, doctor, doctors)
        chosen = doctor
    else:
        chosen = None
        any_within_hours = False
        for candidate in doctors:
            if not _slot_within_hours(ctx, doctor=candidate, starts=starts, ends=ends):
                continue
            any_within_hours = True
            candidate_busy = await _busy_intervals(ctx, day=starts.date(), doctor_id=candidate.id)
            if _slot_free(starts, ends, candidate_busy):
                chosen = candidate
                break
        if chosen is None:
            if not any_within_hours:
                return await _slot_taken(
                    ctx, starts, ends, service, None, doctors, reason="outside_hours"
                )
            return await _slot_taken(ctx, starts, ends, service, None, doctors)

    # Clinic-LOCAL ISO on the draft (the commit parses it the same way);
    # the label is what the model quotes to the patient.
    try:
        tz = ZoneInfo(ctx.clinic.timezone or "Asia/Riyadh")
    except Exception:  # noqa: BLE001 — a bad tz string degrades to Riyadh
        tz = ZoneInfo("Asia/Riyadh")
    local_starts = starts.astimezone(tz)
    draft = booking_flow.build_draft(
        action="book",
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        patient_phone=ctx.patient_phone,
        patient_name=patient_name,
        service_id=str(service.id),
        service_name=service.name,
        doctor_id=str(chosen.id),
        doctor_name=chosen.name,
        starts_at=local_starts.isoformat(),
        appointment_id=None,
        price=float(service.price) if (ctx.show_prices and service.price is not None) else None,
        currency=ctx.clinic.currency,
        notes=notes,
    )
    await booking_flow.store_draft(ctx.session, ctx.tenant_id, ctx.conversation_id, draft)
    return {
        "status": "proposed",
        "proposal": {
            "service_name": service.name,
            "doctor_name": chosen.name,
            "label": format_datetime_label(local_starts),
            "starts_at": local_starts.isoformat(),
            **(
                {"price": _money(service.price), "currency": ctx.clinic.currency}
                if ctx.show_prices and service.price is not None
                else {}
            ),
        },
        "note": "اعرض المعاد ده على المريض واسأله يأكد — الحجز لسه متعملش.",
    }


class ProposeCancellationArgs(_StrictArgs):
    """Propose cancelling the patient's appointment (draft only)."""

    appointment_id: str | None = Field(default=None)


async def _propose_cancellation(
    ctx: ToolContext, *, appointment_id: str | None = None
) -> dict:
    """Resolve the appointment and store a cancellation draft — nothing is cancelled yet."""
    from app.modules.ai.agents.clinic import booking_flow

    resolved = await _resolve_appointment(ctx, appointment_id)
    if isinstance(resolved, dict):
        return resolved
    if resolved.status == "cancelled":
        return {"status": "already_cancelled", **_appointment_view(ctx, resolved)}
    if resolved.status not in ("confirmed", "requested"):
        return {
            "status": "cannot_cancel",
            "reason": resolved.status,
            **_appointment_view(ctx, resolved),
        }
    draft = booking_flow.build_draft(
        action="cancel",
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        patient_phone=ctx.patient_phone,
        patient_name=resolved.patient_name,
        service_id=str(resolved.service_id) if resolved.service_id else None,
        service_name=resolved.service_name,
        doctor_id=str(resolved.doctor_id) if resolved.doctor_id else None,
        doctor_name=resolved.doctor_name,
        starts_at=(
            as_utc_aware(resolved.starts_at).isoformat() if resolved.starts_at else None
        ),
        appointment_id=str(resolved.id),
        price=float(resolved.price) if (ctx.show_prices and resolved.price is not None) else None,
        currency=ctx.clinic.currency,
    )
    await booking_flow.store_draft(ctx.session, ctx.tenant_id, ctx.conversation_id, draft)
    return {
        "status": "proposed",
        "proposal": _appointment_view(ctx, resolved),
        "note": "اعرض الإلغاء ده على المريض واسأله يأكد — المعاد لسه متلغاش.",
    }


class ProposeRescheduleArgs(_StrictArgs):
    """Propose moving the patient's appointment (draft only)."""

    new_starts_at: str = Field(min_length=1, description="ISO datetime of the new slot")
    appointment_id: str | None = Field(default=None)


async def _propose_reschedule(
    ctx: ToolContext, *, new_starts_at: str, appointment_id: str | None = None
) -> dict:
    """Validate the new slot and store a reschedule draft — nothing moves yet."""
    from app.modules.ai.agents.clinic import booking_flow

    resolved = await _resolve_appointment(ctx, appointment_id)
    if isinstance(resolved, dict):
        return resolved
    if resolved.status not in ("confirmed", "requested"):
        return {
            "status": "cannot_reschedule",
            "reason": resolved.status,
            **_appointment_view(ctx, resolved),
        }
    now = _clinic_now(ctx)
    new_start = _parse_starts_at(new_starts_at, now=now)
    duration = 30
    service = None
    if resolved.service_id is not None:
        service = (
            await ctx.session.execute(
                select(ClinicService).where(ClinicService.id == resolved.service_id)
            )
        ).scalar_one_or_none()
        if service is not None:
            duration = service.duration_minutes
    new_end = new_start + timedelta(minutes=duration)
    if new_start <= now:
        return {"status": "slot_taken", "reason": "past", "note": "الوقت ده عدى — اختار وقت تاني."}
    doctors = await _load_doctors(ctx)
    doctor = next((d for d in doctors if d.id == resolved.doctor_id), None)
    if doctor is not None:
        if not _slot_within_hours(ctx, doctor=doctor, starts=new_start, ends=new_end):
            alternatives = await _free_slots_for_day(
                ctx, day=new_start.date(), duration_minutes=duration, doctor=doctor, doctors=doctors
            )
            return {
                "status": "slot_taken",
                "reason": "outside_hours",
                "alternatives": alternatives,
                "note": "الوقت ده بره مواعيد عمل الدكتور — البدائل المتاحة هي دي بس.",
            }
    busy = await _busy_intervals(ctx, day=new_start.date(), doctor_id=resolved.doctor_id)
    old_start = as_utc_aware(resolved.starts_at)
    busy = [(s, e) for s, e in busy if not (old_start and s == old_start)]
    if not _slot_free(new_start, new_end, busy):
        alternatives = await _free_slots_for_day(
            ctx, day=new_start.date(), duration_minutes=duration, doctor=doctor, doctors=doctors
        )
        return {
            "status": "slot_taken",
            "reason": "taken",
            "alternatives": alternatives,
            "note": "الوقت ده محجوز — البدائل المتاحة هي دي بس.",
        }
    try:
        tz = ZoneInfo(ctx.clinic.timezone or "Asia/Riyadh")
    except Exception:  # noqa: BLE001 — a bad tz string degrades to Riyadh
        tz = ZoneInfo("Asia/Riyadh")
    local_new = new_start.astimezone(tz)
    draft = booking_flow.build_draft(
        action="reschedule",
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        patient_phone=ctx.patient_phone,
        patient_name=resolved.patient_name,
        service_id=str(resolved.service_id) if resolved.service_id else None,
        service_name=resolved.service_name,
        doctor_id=str(resolved.doctor_id) if resolved.doctor_id else None,
        doctor_name=resolved.doctor_name,
        starts_at=local_new.isoformat(),
        appointment_id=str(resolved.id),
        price=float(resolved.price) if (ctx.show_prices and resolved.price is not None) else None,
        currency=ctx.clinic.currency,
    )
    await booking_flow.store_draft(ctx.session, ctx.tenant_id, ctx.conversation_id, draft)
    view = _appointment_view(ctx, resolved)
    return {
        "status": "proposed",
        "proposal": {
            **view,
            "new_starts_at": local_new.isoformat(),
            "new_label": format_datetime_label(local_new),
        },
        "note": "اعرض المعاد الجديد ده على المريض واسأله يأكد — المعاد لسه متغيرش.",
    }


# ---------------------------------------------------------------- my appointments


class GetMyAppointmentsArgs(_StrictArgs):
    """The patient's appointments, by the phone bound to the conversation."""

    upcoming_only: bool = Field(default=False)


async def _get_my_appointments(ctx: ToolContext, *, upcoming_only: bool = False) -> dict:
    """Upcoming + past appointments for this phone — never anyone else's."""
    now = datetime.now(UTC)
    rows = (
        await ctx.session.execute(
            select(Appointment)
            .where(
                Appointment.tenant_id == ctx.tenant_id,
                Appointment.clinic_id == ctx.clinic.id,
                Appointment.patient_phone == ctx.patient_phone,
            )
            .order_by(Appointment.starts_at.asc().nullslast())
        )
    ).scalars().all()
    upcoming = [
        _appointment_view(ctx, a)
        for a in rows
        if a.status in ("confirmed", "requested")
        and (a.starts_at is None or as_utc_aware(a.starts_at) >= now)
    ]
    past = [
        _appointment_view(ctx, a)
        for a in rows
        if a.status in ("completed", "cancelled", "no_show")
        or (a.starts_at is not None and as_utc_aware(a.starts_at) < now and a.status == "confirmed")
    ][:5]
    result: dict = {"upcoming": upcoming, "total_upcoming": len(upcoming)}
    if not upcoming_only:
        result["past"] = past
    if not upcoming:
        result["note"] = "مفيش مواعيد جاية على الرقم ده."
    return result


async def _resolve_appointment(
    ctx: ToolContext, appointment_id: str | None
) -> Appointment | dict:
    """Resolve one appointment by id, last-in-focus, or the only upcoming one.

    Returns the row, or a dict asking the patient which appointment (the
    model then asks one clarification question — never guesses).
    """
    target_id: uuid.UUID | None = None
    if appointment_id:
        try:
            target_id = uuid.UUID(appointment_id)
        except ValueError as exc:
            raise DomainError("appointment_id is not a valid uuid") from exc
    if target_id is None:
        from app.modules.ai.agents.clinic.state import load_state

        state = await load_state(ctx.session, ctx.tenant_id, ctx.conversation_id)
        if state is not None and state.last_appointment_id is not None:
            target_id = state.last_appointment_id
    if target_id is not None:
        row = (
            await ctx.session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == ctx.tenant_id,
                    Appointment.id == target_id,
                    Appointment.patient_phone == ctx.patient_phone,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError("appointment not found")
        return row
    mine = await _get_my_appointments(ctx, upcoming_only=True)
    upcoming = mine["upcoming"]
    if len(upcoming) == 1:
        row = (
            await ctx.session.execute(
                select(Appointment).where(
                    Appointment.tenant_id == ctx.tenant_id,
                    Appointment.id == uuid.UUID(upcoming[0]["appointment_id"]),
                )
            )
        ).scalar_one_or_none()
        return row  # type: ignore[return-value]
    return {
        "status": "needs_choice",
        "upcoming": upcoming,
        "note": "فيه أكتر من معاد — اسأل المريض أنهو واحد.",
    }


# ---------------------------------------------------------------- cancel / reschedule


class CancelAppointmentArgs(_StrictArgs):
    """Cancel the patient's appointment (looked up by phone)."""

    appointment_id: str | None = Field(default=None)


async def _cancel_appointment(ctx: ToolContext, *, appointment_id: str | None = None) -> dict:
    """Cancel, free the slot, and surface the first waiting patient."""
    from app.modules.ai.agents.clinic.state import set_last_appointment

    resolved = await _resolve_appointment(ctx, appointment_id)
    if isinstance(resolved, dict):
        return resolved
    if resolved.status == "cancelled":
        return {"status": "already_cancelled", **_appointment_view(ctx, resolved)}
    if resolved.status not in ("confirmed", "requested"):
        return {
            "status": "cannot_cancel",
            "reason": resolved.status,
            **_appointment_view(ctx, resolved),
        }
    resolved.status = "cancelled"
    await set_last_appointment(ctx.session, ctx.tenant_id, ctx.conversation_id, resolved.id)
    # Waitlist: the freed slot goes to the first waiting patient for the
    # same service/doctor. This tool only surfaces them — offering the slot
    # is a worker's job (see jobs.py).
    waiting = (
        await ctx.session.execute(
            select(WaitlistEntry)
            .where(
                WaitlistEntry.tenant_id == ctx.tenant_id,
                WaitlistEntry.clinic_id == ctx.clinic.id,
                WaitlistEntry.status == "waiting",
                WaitlistEntry.service_id == resolved.service_id,
            )
            .order_by(WaitlistEntry.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    view = _appointment_view(ctx, resolved)
    view["status"] = "cancelled"
    if waiting is not None:
        view["waitlist_next"] = {
            "patient_phone": waiting.patient_phone,
            "patient_name": waiting.patient_name,
        }
    return view


class RescheduleAppointmentArgs(_StrictArgs):
    """Move the patient's appointment to a new free slot."""

    new_starts_at: str = Field(min_length=1, description="ISO datetime of the new slot")
    appointment_id: str | None = Field(default=None)


async def _reschedule_appointment(
    ctx: ToolContext, *, new_starts_at: str, appointment_id: str | None = None
) -> dict:
    """Reschedule after checking the new slot is free first."""
    from app.modules.ai.agents.clinic.state import set_last_appointment

    resolved = await _resolve_appointment(ctx, appointment_id)
    if isinstance(resolved, dict):
        return resolved
    if resolved.status not in ("confirmed", "requested"):
        return {
            "status": "cannot_reschedule",
            "reason": resolved.status,
            **_appointment_view(ctx, resolved),
        }
    now = _clinic_now(ctx)
    new_start = _parse_starts_at(new_starts_at, now=now)
    duration = 30
    service = None
    if resolved.service_id is not None:
        service = (
            await ctx.session.execute(
                select(ClinicService).where(ClinicService.id == resolved.service_id)
            )
        ).scalar_one_or_none()
        if service is not None:
            duration = service.duration_minutes
    new_end = new_start + timedelta(minutes=duration)
    if new_start <= now:
        return {"status": "slot_taken", "reason": "past", "note": "الوقت ده عدى — اختار وقت تاني."}
    doctors = await _load_doctors(ctx)
    doctor = next((d for d in doctors if d.id == resolved.doctor_id), None)
    if doctor is not None:
        # Same race + hours guards as booking: serialize this doctor+day,
        # and refuse a time outside the doctor's working hours.
        await _acquire_slot_lock(ctx, doctor_id=doctor.id, day=new_start.date())
        if not _slot_within_hours(ctx, doctor=doctor, starts=new_start, ends=new_end):
            alternatives = await _free_slots_for_day(
                ctx, day=new_start.date(), duration_minutes=duration, doctor=doctor, doctors=doctors
            )
            return {
                "status": "slot_taken",
                "reason": "outside_hours",
                "alternatives": alternatives,
                "note": "الوقت ده بره مواعيد عمل الدكتور — البدائل المتاحة هي دي بس.",
            }
    busy = await _busy_intervals(ctx, day=new_start.date(), doctor_id=resolved.doctor_id)
    # The appointment itself occupies its old slot — exclude it.
    old_start = as_utc_aware(resolved.starts_at)
    busy = [(s, e) for s, e in busy if not (old_start and s == old_start)]
    if not _slot_free(new_start, new_end, busy):
        alternatives = await _free_slots_for_day(
            ctx, day=new_start.date(), duration_minutes=duration, doctor=doctor, doctors=doctors
        )
        return {
            "status": "slot_taken",
            "reason": "taken",
            "alternatives": alternatives,
            "note": "الوقت ده محجوز — البدائل المتاحة هي دي بس.",
        }
    # The update can still collide at the DB level (another turn booked
    # the same slot after our check): the partial unique index fires, and
    # the savepoint rolls back ONLY this move.
    try:
        async with ctx.session.begin_nested():
            resolved.starts_at = new_start.astimezone(UTC)
            resolved.ends_at = new_end.astimezone(UTC)
            resolved.status = "confirmed"
            await ctx.session.flush()
    except IntegrityError:
        alternatives = await _free_slots_for_day(
            ctx, day=new_start.date(), duration_minutes=duration, doctor=doctor, doctors=doctors
        )
        return {
            "status": "slot_taken",
            "reason": "taken",
            "alternatives": alternatives,
            "note": "الوقت ده محجوز — البدائل المتاحة هي دي بس.",
        }
    await set_last_appointment(ctx.session, ctx.tenant_id, ctx.conversation_id, resolved.id)
    # The old time's reminders are now wrong: cancel the pending ones
    # for this appointment and arm fresh ones for the new time.
    from app.modules.ai.agents.clinic.jobs import (
        cancel_pending_jobs,
        enqueue_booking_confirmation,
        schedule_reminders,
    )

    await cancel_pending_jobs(
        ctx.session,
        resolved.id,
        kinds=("reminder_24h", "reminder_2h", "booking_confirmation"),
    )
    await enqueue_booking_confirmation(ctx.session, ctx, resolved)
    await schedule_reminders(ctx.session, ctx, resolved)
    view = _appointment_view(ctx, resolved)
    view["status"] = "rescheduled"
    return view


# ---------------------------------------------------------------- request / waitlist


class SubmitBookingRequestArgs(_StrictArgs):
    """Record a booking REQUEST (no live slots) — the team confirms it."""

    patient_name: str = Field(min_length=1, max_length=255)
    service_id: str = Field(min_length=1, max_length=64)
    preferred_time: str | None = Field(default=None, max_length=500)
    doctor_id: str | None = Field(default=None)
    notes: str | None = Field(default=None, max_length=1000)


async def _submit_booking_request(
    ctx: ToolContext,
    *,
    patient_name: str,
    service_id: str,
    preferred_time: str | None = None,
    doctor_id: str | None = None,
    notes: str | None = None,
) -> dict:
    """A request, not a confirmed appointment — the prompt must say so."""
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
    doctor_name = None
    if doctor_id:
        try:
            doctor = (
                await ctx.session.execute(
                    select(Doctor).where(
                        Doctor.tenant_id == ctx.tenant_id, Doctor.id == uuid.UUID(doctor_id)
                    )
                )
            ).scalar_one_or_none()
        except ValueError as exc:
            raise DomainError("doctor_id is not a valid uuid") from exc
        doctor_name = doctor.name if doctor else None
    appt = Appointment(
        tenant_id=ctx.tenant_id,
        clinic_id=ctx.clinic.id,
        patient_phone=ctx.patient_phone,
        patient_name=patient_name,
        doctor_id=uuid.UUID(doctor_id) if doctor_id else None,
        doctor_name=doctor_name,
        service_id=service.id,
        service_name=service.name,
        price=service.price if ctx.show_prices else None,
        starts_at=None,
        ends_at=None,
        status="requested",
        source="agent",
        notes=notes,
        conversation_id=ctx.conversation_id,
        preferred_time=preferred_time,
    )
    ctx.session.add(appt)
    await ctx.session.flush()
    view = _appointment_view(ctx, appt)
    view["status"] = "requested"
    view["note"] = "ده طلب حجز مش معاد مؤكد — الفريق هيأكد المعاد."
    return view


class JoinWaitlistArgs(_StrictArgs):
    """Register the patient on the waitlist for a service/doctor."""

    service_id: str | None = Field(default=None)
    doctor_id: str | None = Field(default=None)
    preferred_date: str | None = Field(default=None, description="YYYY-MM-DD")
    patient_name: str | None = Field(default=None, max_length=255)


async def _join_waitlist(
    ctx: ToolContext,
    *,
    service_id: str | None = None,
    doctor_id: str | None = None,
    preferred_date: str | None = None,
    patient_name: str | None = None,
) -> dict:
    """Register on the waitlist; ``slot.freed`` offers the slot on."""
    preferred = None
    if preferred_date:
        try:
            preferred = date.fromisoformat(preferred_date.strip())
        except ValueError as exc:
            raise DomainError("preferred_date must be YYYY-MM-DD") from exc
    entry = WaitlistEntry(
        tenant_id=ctx.tenant_id,
        clinic_id=ctx.clinic.id,
        patient_phone=ctx.patient_phone,
        patient_name=patient_name or ctx.patient_name,
        service_id=uuid.UUID(service_id) if service_id else None,
        doctor_id=uuid.UUID(doctor_id) if doctor_id else None,
        preferred_date=preferred,
        status="waiting",
    )
    ctx.session.add(entry)
    await ctx.session.flush()
    ahead = (
        await ctx.session.execute(
            select(WaitlistEntry).where(
                WaitlistEntry.tenant_id == ctx.tenant_id,
                WaitlistEntry.clinic_id == ctx.clinic.id,
                WaitlistEntry.status == "waiting",
                WaitlistEntry.service_id == entry.service_id,
                WaitlistEntry.created_at < entry.created_at,
            )
        )
    ).scalars().all()
    return {
        "status": "waitlisted",
        "waitlist_id": str(entry.id),
        "position": len(ahead) + 1,
        "note": "هنبلغك أول ما يفضى معاد مناسب.",
    }
