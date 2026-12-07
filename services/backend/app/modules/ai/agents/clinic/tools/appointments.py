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
* The booking RULES (past / working hours / overlap / advisory lock /
  idempotency) live in ``app.modules.ai.agents.clinic.booking_validation``
  — the one rulebook the agent tools and the dashboard manual endpoints
  share (sale-readiness audit §3e). The ``_hours_for_day`` /
  ``_busy_intervals`` / ``_slot_free`` / ``_acquire_slot_lock`` /
  ``_slot_within_hours`` / ``_clinic_now`` / ``_parse_starts_at`` names
  below are thin wrappers over it, kept so existing callers keep working.
* Dates/times reach the model as ready-phrased labels with Western
  digits (``_slot_label``) — ISO dates are not quotable facts. The
  ISO ``starts_at`` still rides beside the label: the model must echo
  it back into booking args (``parse_starts_at`` is ISO-only), and
  the ledger grounds its 24h time-of-day as a fact (R2, 2026-12-07),
  so quoting "15:00" no longer fails grounding the way the label's
  "3:00 م" never did.
* Cancel/reschedule look the appointment up BY PHONE (the conversation's
  identity). The patient is never asked for an appointment number.
* A booking REQUEST (no live slots) is never presented as a confirmed
  appointment.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.errors import DomainError, NotFoundError
from app.modules.ai.agents.clinic.booking_validation import (
    SlotRejected,
    acquire_slot_lock,
    busy_intervals,
    clinic_now,
    find_overlapping,
    hours_for_day,
    parse_starts_at,
    slot_free,
    slot_within_hours,
    validate_slot,
)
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


# Shared rulebook (booking_validation): the parse rule is the same one
# the dashboard uses — a naive value is read as clinic-local.
_parse_starts_at = parse_starts_at


def _hours_for_day(hours: list, day: date) -> tuple[time, time] | None:
    """(open, close) for a weekday from a working-hours list, or None if closed."""
    return hours_for_day(hours, day)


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
    return await busy_intervals(
        ctx.session, tenant_id=ctx.tenant_id, clinic_id=ctx.clinic.id,
        day=day, doctor_id=doctor_id,
    )


# Shared rulebook (booking_validation): the overlap predicate is the
# same one the dashboard uses.
_slot_free = slot_free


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
    await acquire_slot_lock(
        ctx.session, tenant_id=ctx.tenant_id, clinic_id=ctx.clinic.id,
        doctor_id=doctor_id, day=day,
    )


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
    return slot_within_hours(clinic=ctx.clinic, doctor=doctor, starts=starts, ends=ends)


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
    elif patient_name and not (row.name or "").strip():
        # P1-9: a model argument must never OVERWRITE a stored name —
        # only fill it when the row has none (channel profile / staff
        # input own the name otherwise).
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
    # P2-5: only a REAL booking turn sets pending_booking — an
    # availability-only question must not make the next turn's
    # prefetch treat it as a booking in progress.
    booking_intent: bool = Field(default=False)


async def _get_free_slots(
    ctx: ToolContext,
    *,
    date: str | None = None,
    doctor_id: str | None = None,
    service_id: str | None = None,
    days: int = 1,
    booking_intent: bool = False,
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
                        ClinicService.clinic_id == ctx.clinic.id,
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
    # Only for a real booking turn (P2-5) — availability-only questions
    # must not set it.
    if service_id and booking_intent:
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
    if (getattr(ctx.clinic, "response_language", None) or "ar") == "en":
        notes = {
            "taken": "That time is already booked — here are the available alternatives.",
            "outside_hours": "That time is outside the doctor's working hours — here are the available alternatives.",
        }
    else:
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
        # ONE rulebook with the manual path (booking_validation): the
        # advisory lock, the working-hours check and the overlap check
        # live there — a model-invented time must not book outside
        # hours or on a day off, and two turns must not book one slot.
        try:
            await validate_slot(
                ctx.session, tenant_id=ctx.tenant_id, clinic=ctx.clinic,
                doctor=doctor, starts=starts, ends=ends, now=now,
            )
        except SlotRejected as rejected:
            return await _slot_taken(
                ctx, starts, ends, service, doctor, doctors, reason=rejected.reason
            )
        chosen = doctor
    else:
        # No doctor requested: take the first doctor actually free then.
        chosen = None
        any_within_hours = False
        for candidate in doctors:
            await acquire_slot_lock(
                ctx.session, tenant_id=ctx.tenant_id, clinic_id=ctx.clinic.id,
                doctor_id=candidate.id, day=starts.date())
            if not slot_within_hours(
                clinic=ctx.clinic, doctor=candidate, starts=starts, ends=ends
            ):
                continue
            any_within_hours = True
            clash = await find_overlapping(
                ctx.session, tenant_id=ctx.tenant_id, clinic_id=ctx.clinic.id,
                doctor_id=candidate.id, starts=starts, ends=ends)
            if clash is None:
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


def _weekday_mismatch(ctx: ToolContext, starts) -> dict | None:
    """Weekday-mismatch outcome (P1-4): the patient's weekday word
    disagrees with the slot's weekday — reject, never book the wrong day."""
    from app.modules.ai.agents.clinic.booking_validation import (
        check_weekday_consistency,
    )

    text = ctx.patient_text or ""
    reason = check_weekday_consistency(text, starts, now=_clinic_now(ctx))
    if reason is None:
        return None
    return {
        "status": "weekday_mismatch",
        "reason": reason,
        "note": "اليوم اللي طلبته مش نفس يوم المعاد — أكّد اليوم الصح قبل ما أقترح معاد. (The weekday you asked for does not match this slot — please confirm the right day.)",
    }


async def _identity_verified(
    ctx: ToolContext, *, claimed_name: str | None
) -> bool:
    """Identity check before cancel/reschedule of a named booking (P1-9).

    When the model passes a name for the patient, it must match the
    stored Patient name for this phone (folded); a mismatch refuses
    WITHOUT disclosing the booking. No name passed = phone-only, as
    before (documented in the handover packet as ``phone_only``).
    """
    if not claimed_name:
        return True
    row = (
        await ctx.session.execute(
            select(Patient).where(
                Patient.tenant_id == ctx.tenant_id,
                Patient.phone == ctx.patient_phone,
            )
        )
    ).scalar_one_or_none()
    if row is None or not (row.name or "").strip():
        return True
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic

    return _fold_arabic(row.name).strip() == _fold_arabic(claimed_name).strip()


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
    _mismatch = _weekday_mismatch(ctx, starts)
    if _mismatch is not None:
        return _mismatch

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
        # Validated by the shared rulebook (booking_validation) — no
        # advisory lock here: a proposal books nothing, and the commit
        # re-validates under the lock.
        if not slot_within_hours(clinic=ctx.clinic, doctor=doctor, starts=starts, ends=ends):
            return await _slot_taken(
                ctx, starts, ends, service, doctor, doctors, reason="outside_hours"
            )
        if await find_overlapping(
            ctx.session, tenant_id=ctx.tenant_id, clinic_id=ctx.clinic.id,
            doctor_id=doctor.id, starts=starts, ends=ends,
        ) is not None:
            return await _slot_taken(ctx, starts, ends, service, doctor, doctors)
        chosen = doctor
    else:
        chosen = None
        any_within_hours = False
        for candidate in doctors:
            if not slot_within_hours(
                clinic=ctx.clinic, doctor=candidate, starts=starts, ends=ends
            ):
                continue
            any_within_hours = True
            clash = await find_overlapping(
                ctx.session, tenant_id=ctx.tenant_id, clinic_id=ctx.clinic.id,
                doctor_id=candidate.id, starts=starts, ends=ends)
            if clash is None:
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
    ctx: ToolContext, *, appointment_id: str | None = None, patient_name: str | None = None
) -> dict:
    """Resolve the appointment and store a cancellation draft — nothing is cancelled yet."""
    from app.modules.ai.agents.clinic import booking_flow

    if not await _identity_verified(ctx, claimed_name=patient_name):
        return {"status": "identity_unverified", "note": "مقدرش ألغي معاد من غير تأكيد الهوية — ابعت الاسم المسجل عند العيادة."}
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
    ctx: ToolContext, *, new_starts_at: str, appointment_id: str | None = None, patient_name: str | None = None
) -> dict:
    """Validate the new slot and store a reschedule draft — nothing moves yet."""
    from app.modules.ai.agents.clinic import booking_flow

    if not await _identity_verified(ctx, claimed_name=patient_name):
        return {"status": "identity_unverified", "note": "مقدرش أغيّر معاد من غير تأكيد الهوية — ابعت الاسم المسجل عند العيادة."}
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
    _mismatch = _weekday_mismatch(ctx, new_start)
    if _mismatch is not None:
        return _mismatch
    duration = 30
    service = None
    if resolved.service_id is not None:
        service = (
            await ctx.session.execute(
                select(ClinicService).where(
                    ClinicService.tenant_id == ctx.tenant_id,
                    ClinicService.clinic_id == ctx.clinic.id,
                    ClinicService.id == resolved.service_id,
                )
            )
        ).scalar_one_or_none()
        if service is not None:
            duration = service.duration_minutes
    new_end = new_start + timedelta(minutes=duration)
    if new_start <= now:
        return {"status": "slot_taken", "reason": "past", "note": "الوقت ده عدى — اختار وقت تاني."}
    doctors = await _load_doctors(ctx)
    doctor = next((d for d in doctors if d.id == resolved.doctor_id), None)
    # Same shared rules as the commit (booking_validation) — working
    # hours, then any overlapping interval — but no advisory lock: a
    # proposal moves nothing, and the commit re-validates under the
    # lock. The appointment itself is excluded by id, and a
    # doctor-less move is checked against the clinic's hours and other
    # doctor-less appointments only.
    if not slot_within_hours(clinic=ctx.clinic, doctor=doctor, starts=new_start, ends=new_end):
        alternatives = await _free_slots_for_day(
            ctx, day=new_start.date(), duration_minutes=duration, doctor=doctor, doctors=doctors
        )
        return {
            "status": "slot_taken",
            "reason": "outside_hours",
            "alternatives": alternatives,
            "note": "الوقت ده بره مواعيد عمل الدكتور — البدائل المتاحة هي دي بس.",
        }
    if await find_overlapping(
        ctx.session, tenant_id=ctx.tenant_id, clinic_id=ctx.clinic.id,
        doctor_id=resolved.doctor_id, starts=new_start, ends=new_end,
        exclude_appointment_id=resolved.id,
    ) is not None:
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
    # The patient must hear nothing more about this appointment: cancel
    # EVERY pending job for it (confirmation, reminders, post-visit,
    # review, treatment and no-show follow-ups), not just the reminders.
    from app.modules.ai.agents.clinic.jobs import cancel_pending_jobs

    await cancel_pending_jobs(ctx.session, resolved.id)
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
                select(ClinicService).where(
                    ClinicService.tenant_id == ctx.tenant_id,
                    ClinicService.clinic_id == ctx.clinic.id,
                    ClinicService.id == resolved.service_id,
                )
            )
        ).scalar_one_or_none()
        if service is not None:
            duration = service.duration_minutes
    new_end = new_start + timedelta(minutes=duration)
    if new_start <= now:
        return {"status": "slot_taken", "reason": "past", "note": "الوقت ده عدى — اختار وقت تاني."}
    doctors = await _load_doctors(ctx)
    doctor = next((d for d in doctors if d.id == resolved.doctor_id), None)
    # ONE rulebook with the manual path (booking_validation): the
    # advisory lock, the working-hours check and the overlap check live
    # there. The appointment itself is excluded by id, and a
    # doctor-less move is checked against the clinic's hours and other
    # doctor-less appointments only.
    try:
        await validate_slot(
            ctx.session, tenant_id=ctx.tenant_id, clinic=ctx.clinic,
            doctor=doctor, starts=new_start, ends=new_end,
            exclude_appointment_id=resolved.id, now=now,
        )
    except SlotRejected as rejected:
        alternatives = await _free_slots_for_day(
            ctx, day=new_start.date(), duration_minutes=duration, doctor=doctor, doctors=doctors
        )
        notes = {
            "outside_hours": "الوقت ده بره مواعيد عمل الدكتور — البدائل المتاحة هي دي بس.",
            "taken": "الوقت ده محجوز — البدائل المتاحة هي دي بس.",
        }
        return {
            "status": "slot_taken",
            "reason": rejected.reason,
            "alternatives": alternatives,
            "note": notes.get(rejected.reason, notes["taken"]),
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


# ---------------------------------------------------------------- consolidated tools (P1-6)

from typing import Literal as _Literal


class ProposeChangeArgs(_StrictArgs):
    """Propose a booking change (draft only — the patient must confirm).

    One draft tool with ``kind`` (book | cancel | reschedule) instead
    of three near-identical tools. Booking fields are nullable (P1-7):
    a missing field means "not yet provided — ask", never an invented
    value. ``starts_at`` is the slot for book, the NEW slot for
    reschedule; cancel needs only the appointment (or none).
    """

    kind: _Literal["book", "cancel", "reschedule"] = Field(description="book | cancel | reschedule")
    patient_name: str | None = Field(default=None, min_length=1, max_length=255)
    service_id: str | None = Field(default=None, min_length=1, max_length=64)
    starts_at: str | None = Field(default=None, min_length=1, description="ISO datetime of the slot (book) or the new slot (reschedule)")
    doctor_id: str | None = Field(default=None)
    appointment_id: str | None = Field(default=None)
    notes: str | None = Field(default=None, max_length=1000)


async def _propose_change(
    ctx: ToolContext,
    *,
    kind: str,
    patient_name: str | None = None,
    service_id: str | None = None,
    starts_at: str | None = None,
    doctor_id: str | None = None,
    appointment_id: str | None = None,
    notes: str | None = None,
) -> dict:
    """Dispatch one draft kind to the existing draft machineries."""
    if kind == "book":
        if not service_id or not starts_at:
            return {
                "status": "missing_fields",
                "note": "محتاج الخدمة والوقت قبل ما أقترح معاد — اسأل المريض عن الناقص.",
            }
        return await _propose_booking(
            ctx,
            patient_name=patient_name or ctx.patient_name or "مريض",
            service_id=service_id,
            starts_at=starts_at,
            doctor_id=doctor_id,
            notes=notes,
        )
    if kind == "cancel":
        return await _propose_cancellation(
            ctx, appointment_id=appointment_id, patient_name=patient_name
        )
    if kind == "reschedule":
        if not starts_at:
            return {
                "status": "missing_fields",
                "note": "محتاج الوقت الجديد قبل ما أقترح تغيير المعاد — اسأل المريض عنه.",
            }
        return await _propose_reschedule(
            ctx,
            new_starts_at=starts_at,
            appointment_id=appointment_id,
            patient_name=patient_name,
        )
    raise DomainError(f"unknown propose_change kind: {kind!r}")


class JoinWaitlistArgsV2(_StrictArgs):
    """Join the waitlist / record a booking request (P1-6).

    One "no slot → record interest" tool with ``reason``:
    ``no_slots`` (waitlist — staff are notified when a slot frees)
    or ``request`` (a booking request the team confirms). The
    downstream handling differs, not the patient's job.
    """

    reason: _Literal["no_slots", "request"] = Field(default="no_slots")
    service_id: str | None = Field(default=None)
    doctor_id: str | None = Field(default=None)
    preferred_date: str | None = Field(default=None, description="YYYY-MM-DD")
    preferred_time: str | None = Field(default=None, max_length=500)
    patient_name: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=1000)


async def _join_waitlist_v2(
    ctx: ToolContext,
    *,
    reason: str = "no_slots",
    service_id: str | None = None,
    doctor_id: str | None = None,
    preferred_date: str | None = None,
    preferred_time: str | None = None,
    patient_name: str | None = None,
    notes: str | None = None,
) -> dict:
    """Waitlist (no_slots) or booking request (request) in one tool."""
    if reason == "request":
        if not service_id:
            return {
                "status": "missing_fields",
                "note": "محتاج الخدمة قبل ما أسجّل طلب الحجز.",
            }
        return await _submit_booking_request(
            ctx,
            patient_name=patient_name or ctx.patient_name or "مريض",
            service_id=service_id,
            preferred_time=preferred_time,
            doctor_id=doctor_id,
            notes=notes,
        )
    return await _join_waitlist(
        ctx,
        service_id=service_id,
        doctor_id=doctor_id,
        preferred_date=preferred_date,
        patient_name=patient_name,
    )
