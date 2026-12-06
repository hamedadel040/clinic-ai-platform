"""One booking-validation rulebook for the agent tools and the dashboard.

Sale-readiness audit §3e: the agent path (``tools/appointments.py``)
and the manual path (``routers/dashboard.py``) used to validate
bookings with different rules — the agent checked working hours, past
slots and any overlapping interval, and serialized the check+insert
with a PostgreSQL advisory lock, while the manual endpoint only
checked for a clash and inserted. Both paths (and reschedule on
either side) now call the functions in this module, so a slot the
agent rejects is a slot the dashboard rejects, with the same reason.

Rules, in the order ``validate_slot`` enforces them:

1. Past — the slot must start after now in the clinic's timezone.
2. Working hours — [starts, ends] must sit inside the doctor's hours
   for that weekday (falling back to the clinic's hours), and not on
   one of the doctor's days off. A doctor-less booking is checked
   against the clinic's hours. A clinic/doctor with no hours
   configured for that weekday rejects the slot: without hours there
   is nothing saying the clinic is open then.
3. Overlap — no confirmed/requested appointment for the same doctor
   (or, for a doctor-less booking, another doctor-less one) may
   overlap [starts, ends] in any way, not just at an identical start
   time. The check can exclude one appointment id (a reschedule
   moving itself).
4. Advisory lock — the check+insert is serialized per doctor+day
   (``pg_advisory_xact_lock``, transaction-scoped) so two concurrent
   bookings cannot both see a free slot. On SQLite the function does
   not exist and the attempt is swallowed; the partial unique index
   on (clinic, doctor, starts_at) is the backstop there — callers
   must still catch ``IntegrityError`` around the insert.
5. Idempotency — ``find_by_idempotency_key`` returns the appointment
   a previous call with the same key already created, so a retried
   call converges on the existing row instead of booking twice.
"""

from __future__ import annotations

import hashlib
import struct
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError

from app.modules.ai.agents.clinic.models import Appointment, Clinic, Doctor
from app.modules.ai.agents.clinic.tools._shared import as_utc_aware

#: Statuses that occupy a slot. A ``requested`` row holding a start
#: time blocks the slot exactly like a confirmed one — the partial
#: unique index on (clinic, doctor, starts_at) covers both, and the
#: agent's busy intervals always included both.
SLOT_OCCUPYING_STATUSES = ("confirmed", "requested")


class SlotRejected(Exception):
    """A slot fails one shared rule. ``reason`` is one of:

    * ``"past"`` — the slot starts at or before now;
    * ``"outside_hours"`` — outside working hours / on a day off / no
      hours configured for that weekday;
    * ``"taken"`` — an overlapping confirmed/requested appointment.
    """

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


#: Weekday names (folded Arabic + English) -> weekday index (Mon=0).
#: Used by the code-side day resolver (P1-4): the model must never do
#: date arithmetic in prose — "السبت" resolves here, as a tool fact.
WEEKDAY_NAMES_AR = {
    "الاثنين": 0, "الثلاثاء": 1, "الاربعاء": 2, "الخميس": 3,
    "الجمعة": 4, "السبت": 5, "الاحد": 6,
}
WEEKDAY_NAMES_EN = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}


def weekday_word_in(text: str | None) -> int | None:
    """Weekday index named in patient text, or None."""
    if not text:
        return None
    from app.modules.ai.agents.clinic.tools._shared import _fold_arabic
    folded = _fold_arabic(text)
    for word, idx in WEEKDAY_NAMES_AR.items():
        if word in folded:
            return idx
    for word in text.lower().split():
        w = word.strip(".,!?")
        if w in WEEKDAY_NAMES_EN:
            return WEEKDAY_NAMES_EN[w]
    return None


def next_weekday_date(weekday: int, now: datetime) -> date:
    """Next occurrence of ``weekday`` after today (never today).

    A weekday name that IS today is ambiguous (today or next week) —
    the resolver never assumes today; callers must ask the patient.
    """
    today = now.date()
    delta = (weekday - today.weekday()) % 7
    if delta == 0:
        delta = 7
    return today + timedelta(days=delta)


def resolve_weekday_date(text: str | None, now: datetime) -> tuple[date, bool] | None:
    """(date, is_today_ambiguous) for a weekday word in ``text``.

    Returns None when no weekday word is present. ``is_today_ambiguous``
    is True when the named weekday is today — the caller should ask
    rather than book.
    """
    wd = weekday_word_in(text)
    if wd is None:
        return None
    return next_weekday_date(wd, now), (wd == now.date().weekday())


def check_weekday_consistency(text: str | None, starts: datetime, *, now: datetime) -> str | None:
    """Failure reason when ``starts``' weekday disagrees with the
    weekday word in the patient's text (P1-4), else None."""
    wd = weekday_word_in(text)
    if wd is None:
        return None
    if starts.weekday() != wd:
        return (
            f"weekday mismatch: patient said weekday {wd} but starts_at "
            f"is weekday {starts.weekday()}"
        )
    return None


def clinic_now(timezone: str | None) -> datetime:
    """Now in the clinic's timezone (weekday/slots are the clinic's, not UTC's)."""
    try:
        tz = ZoneInfo(timezone or "Asia/Riyadh")
    except Exception:
        tz = ZoneInfo("Asia/Riyadh")
    return datetime.now(tz)


def parse_starts_at(value: str, *, now: datetime) -> datetime:
    """Parse an ISO datetime (with timezone) into an aware datetime.

    A naive value is read as clinic-local, like the dashboard's
    ``_as_utc``: the model's ISO strings carry an offset, the
    dashboard's pydantic datetimes may not.
    """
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


def hours_for_day(hours: list, day: date) -> tuple[time, time] | None:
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


def slot_within_hours(
    *, clinic: Clinic, doctor: Doctor | None, starts: datetime, ends: datetime
) -> bool:
    """True when [starts, ends] sits inside the working hours.

    Times are compared in the CLINIC's timezone: ``starts`` may arrive
    as UTC (the model quotes ISO datetimes, the dashboard stores UTC),
    while working hours are clinic-local. With a doctor, the doctor's
    hours win and the clinic's are the fallback, and the doctor's days
    off close the day; without a doctor the clinic's hours decide.
    """
    try:
        tz = ZoneInfo(clinic.timezone or "Asia/Riyadh")
    except Exception:  # noqa: BLE001 — a bad tz string degrades to Riyadh
        tz = ZoneInfo("Asia/Riyadh")
    local_start = starts.astimezone(tz)
    local_end = ends.astimezone(tz)
    if doctor is not None and local_start.date().isoformat() in (doctor.days_off or []):
        return False
    hours = None
    if doctor is not None:
        hours = hours_for_day(doctor.working_hours or [], local_start.date())
    if hours is None:
        hours = hours_for_day(clinic.working_hours or [], local_start.date())
    if hours is None:
        return False
    open_at, close_at = hours
    if not (local_start.time() >= open_at and local_end.time() <= close_at):
        return False
    # Lunch / split-hours breaks (P2-5): an entry may carry
    # "breaks": [{"start": "13:00", "end": "14:00"}] — a slot that
    # overlaps a break is outside hours.
    entry = next(
        (e for e in (doctor.working_hours or [] if doctor is not None else clinic.working_hours or [])
         if int(e.get("weekday", -1)) == local_start.date().weekday()),
        None,
    )
    if entry is None:
        entry = next(
            (e for e in (clinic.working_hours or []) if int(e.get("weekday", -1)) == local_start.date().weekday()),
            None,
        )
    for br in (entry or {}).get("breaks") or []:
        try:
            b_start = time.fromisoformat(str(br["start"]))
            b_end = time.fromisoformat(str(br["end"]))
        except (KeyError, ValueError, TypeError):
            continue
        if local_start.time() < b_end and local_end.time() > b_start:
            return False
    return True


async def acquire_slot_lock(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    doctor_id: uuid.UUID | None,
    day: date,
) -> None:
    """Serialize concurrent bookings for one doctor+day (Postgres only).

    The availability check and the insert are two statements: without a
    lock, two callers can both see a slot free and both book it. The
    lock is transaction-scoped (``pg_advisory_xact_lock``) — it
    serializes every book/reschedule for this doctor+day inside the
    caller's transaction, and releases on commit/rollback. A
    doctor-less booking locks on a ``no-doctor`` sentinel, so
    doctor-less bookings serialize against each other (they only ever
    clash with each other — see ``find_overlapping``). On SQLite
    (tests) the function does not exist — the attempt is swallowed and
    the partial unique index on appointments is the backstop instead.
    """
    key = struct.unpack(
        ">q",
        hashlib.sha256(
            f"{tenant_id}:{clinic_id}:{doctor_id or 'no-doctor'}:{day}".encode()
        ).digest()[:8],
    )[0]
    try:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)").bindparams(key=key)
        )
    except Exception:  # noqa: BLE001 — lock is best-effort (SQLite has no such function)
        return


async def busy_intervals(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    day: date,
    doctor_id: uuid.UUID | None,
) -> list[tuple[datetime, datetime]]:
    """Confirmed/requested appointments occupying ``day``.

    ``doctor_id=None`` means NO filter (every doctor's appointments
    that day) — the slot-generation view. Callers checking one booking
    want ``find_overlapping`` instead, which scopes to one doctor (or
    to doctor-less rows when ``doctor_id`` is None).
    """
    day_start = datetime.combine(day, time.min, tzinfo=UTC)
    day_end = datetime.combine(day, time.max, tzinfo=UTC)
    query = select(Appointment).where(
        Appointment.tenant_id == tenant_id,
        Appointment.clinic_id == clinic_id,
        Appointment.status.in_(SLOT_OCCUPYING_STATUSES),
        Appointment.starts_at.is_not(None),
        Appointment.starts_at >= day_start,
        Appointment.starts_at <= day_end,
    )
    if doctor_id is not None:
        query = query.where(Appointment.doctor_id == doctor_id)
    rows = (await session.execute(query)).scalars().all()
    return [
        (as_utc_aware(r.starts_at), as_utc_aware(r.ends_at))
        for r in rows
        if r.starts_at and r.ends_at
    ]


def slot_free(starts: datetime, ends: datetime, busy: list[tuple[datetime, datetime]]) -> bool:
    """True when [starts, ends] overlaps none of the busy intervals."""
    return all(not (starts < busy_end and ends > busy_start) for busy_start, busy_end in busy)


async def find_overlapping(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    doctor_id: uuid.UUID | None,
    starts: datetime,
    ends: datetime,
    exclude_appointment_id: uuid.UUID | None = None,
) -> Appointment | None:
    """The confirmed/requested appointment overlapping [starts, ends], if any.

    Overlap is ANY overlapping interval (``starts_at < ends AND
    ends_at > starts``), not just an identical start time — the old
    unique index only blocked identical starts, so a 10:15 booking
    over a 10:00–10:30 one used to slip through. Scoped to one doctor,
    or to doctor-less rows when ``doctor_id`` is None: a doctor-less
    booking never clashes with a doctor's, and vice versa. Rows with
    no end time (a request with no slot) never overlap. One
    appointment id may be excluded — a reschedule moving itself.
    """
    starts_utc = starts.astimezone(UTC)
    ends_utc = ends.astimezone(UTC)
    query = select(Appointment).where(
        Appointment.tenant_id == tenant_id,
        Appointment.clinic_id == clinic_id,
        Appointment.status.in_(SLOT_OCCUPYING_STATUSES),
        Appointment.starts_at < ends_utc,
        Appointment.ends_at > starts_utc,
    )
    if doctor_id is not None:
        query = query.where(Appointment.doctor_id == doctor_id)
    else:
        query = query.where(Appointment.doctor_id.is_(None))
    if exclude_appointment_id is not None:
        query = query.where(Appointment.id != exclude_appointment_id)
    return (await session.execute(query.limit(1))).scalar_one_or_none()


async def validate_slot(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    clinic: Clinic,
    doctor: Doctor | None,
    starts: datetime,
    ends: datetime,
    exclude_appointment_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> None:
    """Enforce every shared booking rule for one slot; raise ``SlotRejected``.

    Past → ``"past"``; outside working hours / day off / no hours
    configured → ``"outside_hours"``; overlapping appointment →
    ``"taken"``. The advisory lock is taken first, so the hours and
    overlap checks and the caller's insert are serialized per
    doctor+day. ``starts``/``ends`` must be timezone-aware (UTC
    storage instants); ``now`` defaults to now in the clinic's
    timezone. The caller still inserts inside a savepoint and catches
    ``IntegrityError`` — the lock is best-effort on SQLite and the
    partial unique index is the last line of defense.
    """
    moment = now if now is not None else clinic_now(clinic.timezone)
    if starts <= moment:
        raise SlotRejected("past", "cannot book a past time")
    await acquire_slot_lock(
        session,
        tenant_id=tenant_id,
        clinic_id=clinic.id,
        doctor_id=doctor.id if doctor is not None else None,
        day=starts.date(),
    )
    if not slot_within_hours(clinic=clinic, doctor=doctor, starts=starts, ends=ends):
        raise SlotRejected(
            "outside_hours",
            "outside the doctor's working hours"
            if doctor is not None
            else "outside the clinic's working hours",
        )
    clash = await find_overlapping(
        session,
        tenant_id=tenant_id,
        clinic_id=clinic.id,
        doctor_id=doctor.id if doctor is not None else None,
        starts=starts,
        ends=ends,
        exclude_appointment_id=exclude_appointment_id,
    )
    if clash is not None:
        raise SlotRejected("taken", "slot already booked")


async def find_by_idempotency_key(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    idempotency_key: str,
) -> Appointment | None:
    """The confirmed/requested appointment a previous call with this key made.

    A retried call (a double tap, a lost reply) converges on this row
    instead of booking twice — the same rule the agent's
    ``booking_flow.commit_draft`` applies to draft keys. The partial
    unique index on (clinic, idempotency_key) is the hard guarantee.
    """
    return (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.clinic_id == clinic_id,
                Appointment.idempotency_key == idempotency_key,
                Appointment.status.in_(SLOT_OCCUPYING_STATUSES),
            )
        )
    ).scalar_one_or_none()
