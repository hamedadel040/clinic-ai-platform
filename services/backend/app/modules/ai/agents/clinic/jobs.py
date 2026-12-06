"""Reminder / follow-up jobs — the clinic agent's scheduled work.

AGENT-CLINIC-PLAN.md §2: reminders (24h + 2h), post-visit follow-up and
review requests already exist in the dashboard; the MISSING pieces are
the no-show follow-up and the booking confirmation. This module adds
both, on the same pattern:

* ``enqueue_*`` writes a ``ClinicAgentJob`` row (durable, in the
  caller's transaction). A worker drains ``pending`` rows whose
  ``run_at`` passed and sends the message through the channel gateway.
* ``build_*`` renders the message text from tool-returned facts only
  (ready-phrased labels with Western digits — the same grounding rule
  as the turn).

There is a worker now — ``app/modules/conversations/worker.py``,
driven by ``POST /api/jobs/run`` (see API-CONTRACT.md §WhatsApp
worker): every cron call runs the due jobs, drains pending webhook
events (agent fan-out) and delivers the queued WhatsApp messages.
``mark_no_show`` is the entry point the staff/outside caller uses: it flips the
appointment to ``no_show`` and enqueues the follow-up (~2h later:
"we missed you, want to rebook?").
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.models import Appointment, ClinicAgentJob
from app.modules.ai.agents.clinic.tools._shared import (
    ToolContext,
    as_utc_aware,
    format_datetime_label,
)

NO_SHOW_FOLLOWUP_DELAY = timedelta(hours=2)


def _label(appt: Appointment) -> str:
    starts_at = as_utc_aware(appt.starts_at)
    if starts_at is None:
        return appt.preferred_time or ""
    return format_datetime_label(starts_at)


async def enqueue_job(
    session: AsyncSession,
    ctx: ToolContext,
    *,
    kind: str,
    appointment: Appointment,
    run_at: datetime,
    payload: dict | None = None,
) -> ClinicAgentJob:
    """Enqueue one follow-up job (durable row; a worker sends it)."""
    job = ClinicAgentJob(
        tenant_id=ctx.tenant_id,
        clinic_id=ctx.clinic.id,
        kind=kind,
        appointment_id=appointment.id,
        patient_phone=appointment.patient_phone,
        run_at=run_at,
        status="pending",
        payload=payload or {},
    )
    session.add(job)
    await session.flush()
    return job


async def enqueue_booking_confirmation(
    session: AsyncSession, ctx: ToolContext, appointment: Appointment
) -> ClinicAgentJob | None:
    """Confirmation message right after booking (was missing in the dashboard).

    Channel-aware (P1-11): simulator/chat turns are not WhatsApp —
    they must not enqueue a real WhatsApp confirmation to the test
    phone. ``ctx.channel`` (set by the turn) gates the enqueue; the
    turn's own reply already confirms the booking, so a second
    enqueued confirmation is also de-duplicated here: when the caller
    already told the patient (``ctx.already_confirmed``), no job is
    enqueued at all.
    """
    if getattr(ctx, "channel", None) not in (None, "whatsapp"):
        return None
    if getattr(ctx, "already_confirmed", False):
        return None
    existing = (
        await session.execute(
            select(ClinicAgentJob).where(
                ClinicAgentJob.appointment_id == appointment.id,
                ClinicAgentJob.kind == "booking_confirmation",
                ClinicAgentJob.status == "pending",
            )
        )
    ).scalars().first()
    if existing is not None:
        return existing
    return await enqueue_job(
        session,
        ctx,
        kind="booking_confirmation",
        appointment=appointment,
        run_at=datetime.now(UTC),
        payload={
            "label": _label(appointment),
            "service_name": appointment.service_name,
            "doctor_name": appointment.doctor_name,
            "language": getattr(ctx.clinic, "response_language", None) or "ar",
        },
    )


async def schedule_reminders(
    session: AsyncSession, ctx: ToolContext, appointment: Appointment
) -> list[ClinicAgentJob]:
    """24h + 2h reminders for a confirmed appointment (future ones only).

    Channel-aware (P1-11): no WhatsApp jobs from simulator/chat turns.
    Reminders are only armed when the clinic's reminders module is on
    (P1-10) — the confirmation must not promise a reminder that is off.
    """
    if getattr(ctx, "channel", None) not in (None, "whatsapp"):
        return []
    if not reminders_enabled(ctx.clinic):
        return []
    now = datetime.now(UTC)
    jobs = []
    starts_at = as_utc_aware(appointment.starts_at)
    if starts_at is None:
        return []
    for kind, delta in (("reminder_24h", timedelta(hours=24)), ("reminder_2h", timedelta(hours=2))):
        run_at = starts_at - delta
        if run_at > now:
            jobs.append(
                await enqueue_job(
                    session,
                    ctx,
                    kind=kind,
                    appointment=appointment,
                    run_at=run_at,
                    payload={
                        "label": _label(appointment),
                        "service_name": appointment.service_name,
                        "doctor_name": appointment.doctor_name,
                    },
                )
            )
    return jobs


async def cancel_pending_jobs(
    session: AsyncSession,
    appointment_id: uuid.UUID,
    *,
    kinds: tuple[str, ...] | None = None,
) -> int:
    """Cancel an appointment's still-pending jobs (reschedule re-arms them).

    A rescheduled appointment must not keep the old time's reminders:
    pending rows for the given kinds are flipped to ``cancelled``.
    Returns how many rows were cancelled.
    """
    query = select(ClinicAgentJob).where(
        ClinicAgentJob.appointment_id == appointment_id,
        ClinicAgentJob.status == "pending",
    )
    if kinds:
        query = query.where(ClinicAgentJob.kind.in_(list(kinds)))
    rows = (await session.execute(query)).scalars().all()
    for job in rows:
        job.status = "cancelled"
    return len(rows)


async def schedule_no_show_followup(
    session: AsyncSession, ctx: ToolContext, appointment: Appointment
) -> ClinicAgentJob:
    """No-show follow-up ~2h after the missed appointment."""
    return await enqueue_job(
        session,
        ctx,
        kind="no_show_followup",
        appointment=appointment,
        run_at=datetime.now(UTC) + NO_SHOW_FOLLOWUP_DELAY,
        payload={
            "label": _label(appointment),
            "service_name": appointment.service_name,
            "doctor_name": appointment.doctor_name,
        },
    )


async def mark_no_show(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    appointment_id: uuid.UUID,
) -> Appointment | None:
    """Flip an appointment to ``no_show``, cancel its stale confirmation
    and reminders, and enqueue its follow-up.

    The caller is staff-side (or a worker that detected the miss) — the
    agent never decides a no-show itself.
    """
    from app.modules.ai.agents.clinic.models import Clinic

    appt = (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.clinic_id == clinic_id,
                Appointment.id == appointment_id,
            )
        )
    ).scalar_one_or_none()
    if appt is None or appt.status == "no_show":
        return appt
    clinic = (
        await session.execute(
            select(Clinic).where(Clinic.tenant_id == tenant_id, Clinic.id == clinic_id)
        )
    ).scalar_one_or_none()
    if clinic is None:
        return appt
    appt.status = "no_show"
    # The patient did not come: the confirmation and the 24h/2h reminders
    # for the missed slot are stale — cancel them before arming the
    # no-show follow-up, or the patient gets reminded about a visit
    # they already missed.
    await cancel_pending_jobs(
        session,
        appointment_id,
        kinds=("reminder_24h", "reminder_2h", "booking_confirmation"),
    )
    ctx = ToolContext(
        session=session,
        tenant_id=tenant_id,
        clinic=clinic,
        conversation_id=appt.conversation_id or uuid.uuid4(),
        patient_phone=appt.patient_phone,
        patient_name=appt.patient_name,
    )
    await schedule_no_show_followup(session, ctx, appt)
    return appt


# --- message builders (pure: facts in, Arabic text out) -----------------


def reminders_enabled(clinic) -> bool:
    """True when the clinic's reminders module is enabled (P1-10).

    ``modules`` lists enabled module ids; an empty list means the
    clinic never configured modules, which historically means
    reminders ARE on (they were always scheduled) — so only an
    explicit non-empty list without "reminders" disables them. A
    ``module_settings["reminders"]["enabled"] is False`` also disables.
    """
    modules = getattr(clinic, "modules", None) or []
    if modules and "reminders" not in modules:
        return False
    settings = getattr(clinic, "module_settings", None) or {}
    rem = settings.get("reminders") or {}
    if isinstance(rem, dict) and rem.get("enabled") is False:
        return False
    return True


def build_booking_confirmation(
    appt: Appointment, clinic_name: str, *, language: str = "ar",
    reminders_on: bool = True,
) -> str:
    """Language-aware booking confirmation (P1-11, P1-10).

    The reminder promise is conditional on the module flag — the old
    text promised a reminder unconditionally, even when reminders
    were off for the clinic.
    """
    if language == "en":
        text = (
            f"Your booking at {clinic_name} is confirmed — {appt.service_name or ''} "
            f"with {appt.doctor_name or 'the team'}, {_label(appt)}."
        )
        if reminders_on:
            text += " We'll send you a reminder before your appointment."
        return (text + " If you need to change or cancel, message us here.").strip()
    text = (
        f"تم تأكيد حجزك في {clinic_name} — {appt.service_name or ''} "
        f"مع {appt.doctor_name or 'الفريق'}، {_label(appt)}."
    )
    if reminders_on:
        text += " هنبعتلك تذكير قبل المعاد."
    return (text + " لو محتاج تغيّر أو تلغي، ابعتلنا هنا.").strip()


def build_reminder(
    appt: Appointment, clinic_name: str, *, hours_before: int, language: str = "ar"
) -> str:
    """Language-aware reminder (P1-11)."""
    if language == "en":
        return (
            f"Reminder from {clinic_name}: your {appt.service_name or ''} "
            f"appointment with {appt.doctor_name or 'the team'} {_label(appt)} "
            f"is in {hours_before} hours. See you then — message us if you need to change it."
        ).strip()
    return (
        f"تذكير من {clinic_name}: معادك {appt.service_name or ''} "
        f"مع {appt.doctor_name or 'الفريق'} {_label(appt)} "
        f"(بعد {hours_before} ساعة). مستنينك، ولو محتاج تغيّر المعاد ابعتلنا."
    ).strip()


def build_no_show_followup(
    appt: Appointment, clinic_name: str, *, language: str = "ar"
) -> str:
    """Language-aware no-show follow-up (P1-11)."""
    if language == "en":
        return (
            f"From {clinic_name}: you missed your {appt.service_name or ''} "
            f"appointment {_label(appt)}. Would you like to book another time? "
            "Send us a day and time that works for you."
        ).strip()
    return (
        f"من {clinic_name}: فاتك معاد {appt.service_name or ''} {_label(appt)} "
        "ومقدّرناش نشوفك. تحب نحجزلك معاد تاني؟ ابعتلنا اليوم والوقت المناسب."
    ).strip()


def build_post_visit_followup(
    appt: Appointment, clinic_name: str, *, language: str = "ar"
) -> str:
    """Language-aware post-visit follow-up (P1-11)."""
    if language == "en":
        return (
            f"From {clinic_name}: how are you after your visit? If you have "
            "any questions about what was done in your session, message us "
            "here and someone from the team will reply."
        ).strip()
    return (
        f"من {clinic_name}: إزيك بعد زيارتك؟ لو عندك أي استفسار عن اللي اتعمل "
        "في الجلسة، ابعتلنا هنا وحد من الفريق هيرد عليك."
    ).strip()


def build_review_request(appt: Appointment, clinic_name: str) -> str:
    return (
        f"من {clinic_name}: شكرًا إنك زرتنا. لو حابب تقولنا رأيك في الزيارة، "
        "ابعتلنا تقييمك هنا — رأيك بيفرق معانا."
    ).strip()


# --- no-show sweeper + outbound rebooking (P1-14 / P2-5) ---------------

async def sweep_no_shows(
    session: AsyncSession, tenant_id: uuid.UUID, clinic_id: uuid.UUID
) -> int:
    """Mark passed confirmed appointments ``no_show`` (P2-5).

    The follow-up used to depend on staff remembering to flip the
    status by hand; the sweeper runs on the jobs cron and flips any
    confirmed appointment whose end passed, arming the follow-up via
    ``mark_no_show``. Returns how many were flipped.
    """
    now = datetime.now(UTC)
    rows = (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.clinic_id == clinic_id,
                Appointment.status == "confirmed",
                Appointment.ends_at.is_not(None),
                Appointment.ends_at < now,
            )
        )
    ).scalars().all()
    count = 0
    for appt in rows:
        await mark_no_show(session, tenant_id, clinic_id, appt.id)
        count += 1
    return count


async def schedule_no_show_rebooking(
    session: AsyncSession, ctx: ToolContext, appointment: Appointment
) -> ClinicAgentJob | None:
    """Outbound rebooking offer for a no-show (P1-14, Luma pattern).

    Enqueues a ``no_show_followup`` job (the Meta-approved Utility
    template ``no_show_followup`` + consent records are external
    dependencies — the job is only armed when the clinic has
    ``module_settings["outbound_rebooking"]["enabled"]``; without
    that flag the follow-up stays a plain message, never an outbound
    AI rebooking attempt). The drain sends it only while the
    appointment is still ``no_show`` and inside the WhatsApp window.
    """
    settings = (getattr(ctx.clinic, "module_settings", None) or {}).get(
        "outbound_rebooking"
    ) or {}
    if not settings.get("enabled"):
        return None
    if appointment.status != "no_show":
        return None
    return await enqueue_job(
        session,
        ctx,
        kind="no_show_followup",
        appointment=appointment,
        run_at=datetime.now(UTC) + NO_SHOW_FOLLOWUP_DELAY,
        payload={
            "label": _label(appointment),
            "service_name": appointment.service_name,
            "doctor_name": appointment.doctor_name,
            "rebooking": True,
            "language": getattr(ctx.clinic, "response_language", None) or "ar",
        },
    )
