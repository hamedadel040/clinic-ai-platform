"""Turn coordinator — one clinic turn, start to finish.

Ported from the store agent's ``turn.py`` (same ordered flow, clinic
deltas):

    intake → state load → image gate → runner → grounding → patch

* Identity is the PATIENT's phone (bound server-side), never an invoice
  number or appointment code.
* The vision pipeline is gone: the image gate classifies the first
  photo only — payment proof / complaint → fixed ack + handover, a
  clinical photo → handover reason ``medical``, anything else → the
  model answers from the image itself.
* A medical question in TEXT is gated the same way, before any model
  call (``medical.py``) — the prompt alone is not a backstop — and a
  draft that gives medical advice is withheld and handed over.
* The runner sees the thread's history (``history.py``), the booking
  being collected (``pending_booking``), the appointment in focus
  (``last_appointment_id``) and one digit-free line about the patient —
  the agent remembers across turns instead of re-asking.
* The clinic's dialect / response language / greeting feed the prompt
  when the caller doesn't supply a style directive.
* State patch vocabulary is ``shown_services`` / ``sent_media``
  (append-only); ``pending_booking`` / ``last_appointment_id`` are set
  server-side by the booking tools, never by the model.
* Grounding: every number the draft uses must trace to a tool result; a
  failed check yields NO reply — the hook records a handover and the
  patient hears nothing from the agent. Silence beats a wrong price or
  appointment time (decided behavior, kept from the store agent).
* 45-second wall-clock deadline; the coordinator stops spending after
  the first model call (no regeneration, no second image pass).
* The runner is injectable — tests substitute a fake; production uses
  ``SimpleRunner`` with the env-configured model client.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.grounding import (
    check_grounding,
    check_unsourced_numerals,
)
from app.modules.ai.agents.clinic.history import load_history
from app.modules.ai.agents.clinic.image_gate import (
    CLINICAL_PHOTO_ACK,
    SENSITIVE_IMAGE_ACK,
    ImageKind,
    classify_image_kind,
)
from app.modules.ai.agents.clinic.intake import InboundTurn, build_turn
from app.modules.ai.agents.clinic.ledger import facts_from_tool_calls
from app.modules.ai.agents.clinic.llm import ModelClient, ModelNotConfigured, default_model_client
from app.modules.ai.agents.clinic.medical import (
    MEDICAL_QUESTION_ACK,
    draft_contains_medical_advice,
    is_medical_question,
)
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicService,
    Doctor,
    Patient,
)
from app.modules.ai.agents.clinic.prompts import StyleDirective
from app.modules.ai.agents.clinic.runner import AgentRunResult, SimpleRunner
from app.modules.ai.agents.clinic.state import StaleStateError, apply_patch, load_state
from app.core.errors import DomainError

logger = logging.getLogger(__name__)

#: Wall-clock ceiling for the whole turn. The coordinator cannot interrupt
#: the runner mid-call; it stops spending AFTER the first model call (no
#: regeneration, no second image pass).
TURN_DEADLINE_SECONDS = 45.0

#: Photos processed per turn — the rest are acknowledged, not interpreted.
MAX_PHOTOS_PER_TURN = 1

#: The voice message the model sees when a voice note arrived untranscribed.
VOICE_ECHO_SENTINEL = "[رسالة صوتية لم تُنسَّخ بعد]"


def _today_weekday(timezone: str | None) -> int:
    """The clinic's weekday index: the clinic timezone when usable, UTC otherwise."""
    from zoneinfo import ZoneInfo

    try:
        if timezone:
            return datetime.now(ZoneInfo(timezone)).weekday()
    except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
        pass
    return datetime.now(UTC).weekday()


_ARABIC_WEEKDAYS = {
    0: "الاثنين",
    1: "الثلاثاء",
    2: "الاربعاء",
    3: "الخميس",
    4: "الجمعة",
    5: "السبت",
    6: "الاحد",
}


@dataclass(slots=True)
class TurnInput:
    """Everything the coordinator needs, owned by the caller (the hook)."""

    tenant_id: uuid.UUID
    conversation_id: uuid.UUID
    agent_id: uuid.UUID
    # The patient, by the phone bound to the conversation (server-side).
    patient_phone: str
    patient_name: str | None = None
    patient_locale: str | None = None
    # The message this turn answers — keys the runner's tool-call idempotency.
    inbound_message_id: uuid.UUID | None = None
    # --- raw message fields, passed straight to build_turn ---
    body: str | None = None
    content_type: str | None = None
    attachments: list[tuple[str, str | None]] = field(default_factory=list)
    transcript: str | None = None
    # storage_key → provider-fetchable URL, minted OUTSIDE the agent.
    image_urls: dict[str, str] = field(default_factory=dict)
    # Retrieved knowledge snippets, owned by the caller (the hook).
    knowledge_context: str | None = None
    # The channel the patient is talking on (reply windows differ per channel).
    channel: str | None = None
    # The clinic's IANA timezone: the weekday line is computed HERE so
    # "today" is the clinic's today, not UTC's.
    clinic_timezone: str | None = None
    # Direct-Omni input: the caller determined the newest message's audio will
    # ride the model call itself. When True the "voice not transcribed yet"
    # context line must NOT fire.
    audio_rides: bool = False
    # Server-chosen style directive (dialect, formality, response_language).
    style_directive: StyleDirective | None = None


@dataclass(slots=True)
class TurnOutcome:
    """What the turn decided — the caller's reply surface and the book."""

    reply: str | None
    media: list[dict] = field(default_factory=list)
    state_version: int = 0
    grounding: str = "skipped_no_facts"
    blocked_reason: str | None = None
    # Whether the runner actually gathered tool evidence this turn.
    tool_calls_made: list[dict] = field(default_factory=list)
    deadline_exceeded: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    run_id: uuid.UUID | None = None
    # A handover this turn REQUIRES (policy-level, e.g. a sensitive image).
    # Model-initiated handovers are written by the handover_to_human tool
    # itself; this field is only for exits the model never sees.
    handover_reason: str | None = None
    handover_note: str | None = None


async def _load_clinic(session: AsyncSession, tenant_id: uuid.UUID) -> Clinic | None:
    """The tenant's clinic row (one clinic per tenant in v1)."""
    return (
        await session.execute(select(Clinic).where(Clinic.tenant_id == tenant_id))
    ).scalar_one_or_none()


async def _shown_line(
    session: AsyncSession, tenant_id: uuid.UUID, shown_ids: list[str]
) -> str | None:
    """The numbered shown-services context, with NAMES.

    The referent resolver is gone — "التاني" is the model's call now, and
    it needs a numbered list it can count. Names, not bare ids: a list of
    UUIDs is exactly the cryptic-identifier shape that degrades model
    precision. The id stays on each line so the model can call
    get_service_details / get_service_photos directly.
    """
    if not shown_ids:
        return None
    rows = (
        await session.execute(
            select(ClinicService.id, ClinicService.name).where(
                ClinicService.tenant_id == tenant_id,
                ClinicService.id.in_([uuid.UUID(str(sid)) for sid in shown_ids]),
            )
        )
    ).all()
    names = {str(sid): name for sid, name in rows}
    numbered = "\n".join(
        f"{position}. {names.get(sid, 'خدمة غير معروفة')} (id={sid})"
        for position, sid in enumerate(shown_ids, 1)
    )
    return "الخدمات اللي اعرضت على المريض بالترتيب:\n" + numbered


def _relative_day_label(day_iso: str | None, timezone: str | None) -> str | None:
    """A day as a word, never a digit: "النهارده" / "بكرة" / weekday name.

    Context lines feed the model, and any numeral in them becomes an
    ungrounded numeral the moment the model repeats it (see
    AGENT-BRAIN-AUDIT.md §10) — so dates in context are always words.
    The exact date/time stays a tool fact, via get_my_appointments.
    """
    if not day_iso:
        return None
    from datetime import date as _date

    try:
        day = _date.fromisoformat(day_iso[:10])
    except ValueError:
        return None
    from zoneinfo import ZoneInfo

    try:
        today = datetime.now(ZoneInfo(timezone) if timezone else UTC).date()
    except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
        today = datetime.now(UTC).date()
    if day == today:
        return "النهارده"
    from datetime import timedelta

    if day == today + timedelta(days=1):
        return "بكرة"
    return _ARABIC_WEEKDAYS[day.weekday()]


def _day_part_label(starts_at) -> str:
    """Morning/afternoon/evening as a word — the time's shape, not its digits."""
    if starts_at is None:
        return ""
    hour = starts_at.hour
    if hour < 12:
        return "الصبح"
    if hour < 17:
        return "بعد الضهر"
    return "المساء"


async def _pending_booking_line(
    session: AsyncSession, tenant_id: uuid.UUID, pending: dict | None, timezone: str | None
) -> str | None:
    """The booking being collected, as a digit-free context line.

    `pending_booking` is set server-side by get_free_slots (service +
    doctor + day the patient was looking at) — this is what makes a
    multi-turn booking survive: the model doesn't re-ask for the service
    or the day it already has.
    """
    if not pending:
        return None
    parts = ["الحجز الجاري تجميعه:"]
    service_id = pending.get("service_id")
    if service_id:
        try:
            row = (
                await session.execute(
                    select(ClinicService).where(
                        ClinicService.tenant_id == tenant_id,
                        ClinicService.id == uuid.UUID(str(service_id)),
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                parts.append(f"خدمة {row.name}")
        except (ValueError, TypeError):
            pass
    doctor_id = pending.get("doctor_id")
    if doctor_id:
        try:
            row = (
                await session.execute(
                    select(Doctor).where(
                        Doctor.tenant_id == tenant_id,
                        Doctor.id == uuid.UUID(str(doctor_id)),
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                parts.append(f"مع {row.name}")
        except (ValueError, TypeError):
            pass
    day_label = _relative_day_label(pending.get("date"), timezone)
    if day_label:
        parts.append(f"يوم {day_label}")
    if len(parts) == 1:
        return None
    return " ".join(parts)


async def _appointment_focus_line(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    appointment_id: uuid.UUID | None,
    timezone: str | None,
) -> str | None:
    """The appointment in focus (cancel/reschedule follow-ups), digit-free."""
    if appointment_id is None:
        return None
    from app.modules.ai.agents.clinic.tools._shared import as_utc_aware

    row = (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.id == appointment_id,
            )
        )
    ).scalar_one_or_none()
    if row is None or row.status not in ("confirmed", "requested"):
        return None
    # Say plainly that this appointment EXISTS and is booked: the old
    # wording ("المعاد اللي بنتكلم عنه") left the model unsure whether
    # it was booked yet, so after a successful booking it re-checked
    # free slots, found the hour gone (taken by its own booking) and
    # told the patient the slot "isn't available" (live test run 4).
    header = (
        "المعاد المحجوز والمؤكد:"
        if row.status == "confirmed"
        else "المعاد اللي بنتكلم عنه:"
    )
    parts = [header]
    if row.service_name:
        parts.append(row.service_name)
    if row.doctor_name:
        parts.append(f"مع {row.doctor_name}")
    starts = as_utc_aware(row.starts_at)
    if starts is not None:
        try:
            from zoneinfo import ZoneInfo

            local = starts.astimezone(ZoneInfo(timezone) if timezone else UTC)
        except Exception:  # noqa: BLE001 — a bad tz string degrades to UTC
            local = starts
        parts.append(_relative_day_label(local.date().isoformat(), timezone) or "")
        parts.append(_day_part_label(local))
    return " ".join(p for p in parts if p)


async def _patient_line(session: AsyncSession, tenant_id: uuid.UUID, phone: str) -> str:
    """One digit-free line about this patient: new / returning / missed before.

    No numerals on purpose (see _relative_day_label): "زار 3 مرات" would
    be an ungrounded numeral the moment the model repeats it.
    """
    patient = (
        await session.execute(
            select(Patient).where(Patient.tenant_id == tenant_id, Patient.phone == phone)
        )
    ).scalar_one_or_none()
    if patient is None:
        return "دي أول مرة المريض ده يتواصل."
    no_show = (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.patient_phone == phone,
                Appointment.status == "no_show",
            ).limit(1)
        )
    ).scalar_one_or_none()
    if no_show is not None:
        return "مريض قديم — فاته معاد قبل كده."
    if (patient.visits or 0) > 0:
        return "مريض قديم — زار العيادة قبل كده."
    return "المريض ده مسجل عندنا."


def _context_lines(
    turn: InboundTurn,
    shown_line: str | None,
    patient_name: str | None,
    patient_locale: str | None,
    channel: str | None,
    clinic_timezone: str | None,
    skipped_photos: int,
    audio_rides: bool = False,
    include_ambient: bool = True,
    patient_line: str | None = None,
    pending_booking_line: str | None = None,
    appointment_focus_line: str | None = None,
) -> str | None:
    """The system-owned context block, or None when there is nothing to say.

    System-generated facts only (state, patient identity) — never patient
    text, which rides the user message where it belongs. These lines are
    the model's EYES, not its instructions.
    """
    lines: list[str] = []
    if include_ambient:
        # Today, as a WEEKDAY with no digits: a numeral here would be an
        # ungrounded numeral the moment the model repeats it — weekday
        # names carry no numbers, so the reply stays honest AND grounded.
        lines.append("النهارده " + _ARABIC_WEEKDAYS[_today_weekday(clinic_timezone)])
        if channel:
            lines.append(f"القناة: {channel}")
    if patient_name:
        line = f"اسم المريض: {patient_name}"
        if patient_locale:
            line += f" (لغة المريض: {patient_locale})"
        lines.append(line)
    if include_ambient and patient_line:
        # System-owned memory lines ride with the ambient block: an
        # empty turn (no patient text at all) must stay empty, or the
        # empty-turn short-circuit never fires.
        lines.append(patient_line)
    if shown_line:
        lines.append(shown_line)
    if include_ambient and pending_booking_line:
        lines.append(pending_booking_line)
    if include_ambient and appointment_focus_line:
        lines.append(appointment_focus_line)
    if skipped_photos:
        # Digit-free on purpose: a count here ("فيه 2 صورة") would be an
        # ungrounded numeral the moment the model repeats it.
        lines.append("فيه صور إضافية لم تُحلَّل في هذه الدورة.")
    if turn.has_voice and not turn.voice_transcript and not audio_rides:
        lines.append("بعت المريض رسالة صوتية ولسه متنسّختش — اعرض عليه يكتبها.")
    if turn.other_media:
        lines.append("فيه مرفق غير متاح للتحليل (ملف/فيديو/موقع) — اعترف بيه فقط.")
    return "\n".join(lines) if lines else None


def _message_text(turn: InboundTurn, image_used: bool) -> str:
    """The user-message slot: the patient's own words, or a bare marker."""
    if turn.text:
        return turn.text
    if image_used:
        return "بعت لي صورة."
    if turn.has_voice:
        if turn.voice_transcript:
            return turn.voice_transcript
        return VOICE_ECHO_SENTINEL
    if turn.other_media:
        return "بعت لي مرفق."
    return ""


async def run_clinic_turn(
    session: AsyncSession,
    params: TurnInput,
    *,
    runner: SimpleRunner | None = None,
    model_client: ModelClient | None = None,
    deadline_seconds: float = TURN_DEADLINE_SECONDS,
) -> TurnOutcome:
    """One clinic turn through the whole stack."""
    started = time.monotonic()
    _runner = runner or SimpleRunner(client=model_client or default_model_client())

    turn = build_turn(
        body=params.body,
        content_type=params.content_type,
        attachments=params.attachments,
        transcript=params.transcript,
    )

    clinic = await _load_clinic(session, params.tenant_id)
    if clinic is None:
        return TurnOutcome(reply=None, blocked_reason="no_clinic_configured")

    state = await load_state(session, params.tenant_id, params.conversation_id)
    state_version = state.state_version if state else 0

    # Medical gate (server-side, before ANY model call): a medical
    # question hands over immediately with reason `medical` — the prompt
    # alone is not a backstop, a model can answer anyway. Same shape as
    # the image gate below: fixed ack, no diagnosis, no model call.
    if turn.text and is_medical_question(turn.text):
        logger.info("clinic.medical_handover_text")
        return TurnOutcome(
            reply=MEDICAL_QUESTION_ACK,
            handover_reason="medical",
            handover_note="text:medical_question",
            state_version=state_version,
        )

    # Image gate: first photo only (v1); URLs are minted by the caller, keys
    # without one are acknowledged as unprocessed rather than dropped.
    # A classifier FAILURE degrades to OTHER (no retrieval, no match) — never
    # to a diagnosis, never fails the turn.
    image_urls_for_model: list[str] = []
    classified_kind: ImageKind | None = None
    processed = 0
    for key in turn.image_keys[:MAX_PHOTOS_PER_TURN]:
        url = params.image_urls.get(key)
        if not url:
            continue
        processed += 1
        if classified_kind is None:
            classified_kind = await classify_image_kind(_runner.client, url)
        if classified_kind in (ImageKind.PAYMENT_PROOF, ImageKind.COMPLAINT):
            # Enforced SERVER-SIDE, before any model call on the image: a
            # payment proof or complaint photo goes to a human. The fixed
            # ack states receipt without confirming money details nobody
            # has verified.
            reason = (
                "payment_proof_requires_human"
                if classified_kind is ImageKind.PAYMENT_PROOF
                else "complaint_requires_human"
            )
            logger.info(
                "clinic.image_handover_preclass storage_key=%s kind=%s",
                key,
                classified_kind.value,
            )
            return TurnOutcome(
                reply=SENSITIVE_IMAGE_ACK,
                handover_reason="policy",
                handover_note=f"image:{reason}",
                state_version=state_version,
            )
        if classified_kind is ImageKind.CLINICAL_PHOTO:
            # A clinical photo is never diagnosed and never described back
            # as a diagnosis. Handover reason `medical`, immediately.
            logger.info(
                "clinic.image_handover_medical storage_key=%s",
                key,
            )
            return TurnOutcome(
                reply=CLINICAL_PHOTO_ACK,
                handover_reason="medical",
                handover_note="image:clinical_photo",
                state_version=state_version,
            )
        # OTHER: no retrieval egress; the model answers from the image itself.
        image_urls_for_model.append(url)
    skipped_photos = len(turn.image_keys) - processed

    shown = list(state.shown_services) if state else []
    shown_line = await _shown_line(session, params.tenant_id, shown)
    # Cross-turn memory the model actually sees: the thread so far
    # (history), the booking being collected (pending_booking), the
    # appointment in focus (last_appointment_id), and who this patient
    # is (Patient row). All rendered digit-free — a numeral in a context
    # line is an ungrounded numeral the moment the model repeats it.
    history = await load_history(
        session,
        params.tenant_id,
        params.conversation_id,
        exclude_message_id=params.inbound_message_id,
    )
    pending_line = await _pending_booking_line(
        session,
        params.tenant_id,
        state.pending_booking if state else None,
        params.clinic_timezone or clinic.timezone,
    )
    focus_line = await _appointment_focus_line(
        session,
        params.tenant_id,
        state.last_appointment_id if state else None,
        params.clinic_timezone or clinic.timezone,
    )
    patient_line = await _patient_line(session, params.tenant_id, params.patient_phone)
    has_content = bool(
        turn.text
        or turn.voice_transcript
        or turn.has_voice
        or turn.other_media
        or shown_line
        or turn.image_keys
    )
    context = _context_lines(
        turn,
        shown_line,
        params.patient_name,
        params.patient_locale,
        params.channel,
        params.clinic_timezone or clinic.timezone,
        skipped_photos,
        audio_rides=params.audio_rides,
        include_ambient=has_content,
        patient_line=patient_line,
        pending_booking_line=pending_line,
        appointment_focus_line=focus_line,
    )
    user_message = _message_text(turn, bool(image_urls_for_model))
    if not user_message and not context:
        # Nothing actionable arrived (e.g. an empty body after stripping).
        return TurnOutcome(
            reply=None,
            state_version=state_version,
            blocked_reason="empty_turn",
        )

    try:
        result: AgentRunResult = await _runner.run(
            session,
            params.tenant_id,
            agent_id=params.agent_id,
            conversation_id=params.conversation_id,
            inbound_message_id=params.inbound_message_id,
            user_message=user_message,
            clinic=clinic,
            patient_phone=params.patient_phone,
            patient_name=params.patient_name,
            knowledge_context=params.knowledge_context,
            context_lines=context,
            style_directive=params.style_directive,
            image_urls=image_urls_for_model or None,
            timeout_seconds=deadline_seconds,
            history=history or None,
        )
    except ModelNotConfigured:
        return TurnOutcome(
            reply=None,
            state_version=state_version,
            blocked_reason="model_not_configured",
        )
    except DomainError as exc:
        # A model failure (gateway down after retries, malformed
        # response) must not raise out of the turn: the caller gets a
        # blocked turn it can retry, not a 500. No handover — a transient
        # failure is not a reason to wake a human. The patient still gets
        # a short honest reply instead of silence (a 429 on the gateway
        # must not look like the clinic ignoring them); the wording
        # claims nothing about booking state, and carries no numeral so
        # grounding never trips on it.
        logger.warning("clinic.turn_model_error error=%s", exc)
        return TurnOutcome(
            reply="حصلت مشكلة مؤقتة في الاتصال ومقدرتش أكمل ردّي دلوقتي — جرّب تبعت رسالتك تاني بعد شوية.",
            state_version=state_version,
            blocked_reason="model_error",
        )

    deadline_exceeded = (time.monotonic() - started) > deadline_seconds
    grounding = "skipped_no_facts"
    reply: str | None = result.content
    blocked_reason: str | None = None

    if result.guardrail_decision != "allow":
        reply = None
        blocked_reason = f"guardrail:{result.guardrail_reason}"
    elif result.content and draft_contains_medical_advice(result.content):
        # Draft-reply scan: the model diagnosed / prescribed / dosed
        # despite the prompt. Withhold it and hand over — the patient
        # must never receive medical advice from the agent.
        reply = None
        blocked_reason = "guardrail:medical_advice"
    elif result.content:
        facts = facts_from_tool_calls(result.tool_calls_made)
        if not facts:
            # No tool produced a fact, so grounding has nothing to compare
            # against. A numeral is allowed only as an echo of the
            # patient's own message (or 0, a legitimate "none"). Anything
            # else is invented — a price, an hour, a duration — and the
            # patient must not receive it. Withholding hands the turn to a
            # human (silence beats an invented appointment time).
            grounding = "skipped_no_facts"
            reason = check_unsourced_numerals(result.content, user_message)
            if reason is not None:
                grounding = "failed"
                reply = None
                blocked_reason = f"grounding:{reason}"
        else:
            # No regeneration HERE: the runner already owns the one
            # grounded regen. A reply that survived it does not need a
            # second deterministic bounce; the deadline only reports lateness.
            # Patient-echoed numerals (this turn + history) are grounded.
            patient_messages = [user_message] + [
                item.get("content") or ""
                for item in (history or [])
                if item.get("role") == "user" and item.get("content")
            ]
            reason = check_grounding(result.content, facts, patient_messages)
            if reason is None:
                grounding = "ok"
            else:
                grounding = "failed"
                reply = None
                blocked_reason = f"grounding:{reason}"

    # State patch: what THIS run actually SHOWED, append-only. A stale
    # version means a concurrent turn moved the row — the lists are
    # append-only and deduped, so re-applying against a fresh read is
    # idempotent.
    new_shown = list(result.shown_service_ids)
    new_media = [str(m["image_id"]) for m in result.media if m.get("image_id") is not None]
    final_version = state_version
    if new_shown or new_media:
        patch: dict[str, list[str]] = {}
        if new_shown:
            patch["shown_services"] = new_shown
        if new_media:
            patch["sent_media"] = new_media
        try:
            patched = await apply_patch(
                session,
                params.tenant_id,
                params.conversation_id,
                patch,
                expected_version=state_version,
            )
        except StaleStateError:
            patched = await apply_patch(session, params.tenant_id, params.conversation_id, patch)
        final_version = patched.state_version

    # An empty draft after the runner's one re-ask: say so explicitly
    # instead of returning a silent turn with no reason.
    if reply is None and blocked_reason is None and not result.content:
        blocked_reason = "empty_reply"

    # A grounding failure withholds the reply — the caller must hand the
    # conversation over (the hook records a handover; the patient hears
    # nothing from the agent).
    handover_reason = None
    handover_note = None
    if blocked_reason is not None and blocked_reason.startswith("grounding:"):
        handover_reason = "policy"
        handover_note = blocked_reason
    elif blocked_reason == "guardrail:medical_advice":
        handover_reason = "medical"
        handover_note = blocked_reason
    elif result.handover_reason is not None:
        # The model itself escalated (the tool already recorded the
        # handover row — idempotent, so the caller re-requesting it is
        # safe). Surface it so the caller knows the thread is human now.
        handover_reason = result.handover_reason
        handover_note = "model: handover_to_human"

    return TurnOutcome(
        reply=reply,
        media=result.media,
        state_version=final_version,
        grounding=grounding,
        blocked_reason=blocked_reason,
        tool_calls_made=result.tool_calls_made,
        deadline_exceeded=deadline_exceeded,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
        run_id=result.run_id,
        handover_reason=handover_reason,
        handover_note=handover_note,
    )
