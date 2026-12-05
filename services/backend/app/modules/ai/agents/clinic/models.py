"""Clinic agent domain models.

These are the clinic's own tables (one clinic per tenant in v1), shaped
after the dashboard's Base44 entities (``Clinic`` / ``Appointment`` /
``Patient`` / ``Conversation`` / ``Message``):

* ``Clinic`` — one row per tenant: identity, specialty, timezone,
  currency, dialect, persona, toggles (``show_prices``,
  ``handoff_enabled``), deposit policy, working hours, branches,
  insurance / payment methods, policy texts.
* ``ClinicService`` / ``Doctor`` — what the clinic offers and who
  offers it. ``duration_minutes`` is per service (the dashboard's
  booking tool hard-coded 30 — this table is the fix).
* ``Patient`` — keyed by phone (the conversation's identity).
* ``Appointment`` — the booking itself (confirmed / requested /
  cancelled / completed / no_show).
* ``ClinicPlaybook`` / ``ClinicKnowledgeItem`` — the clinic's written
  answers and published facts the agent quotes.
* ``ConversationAgentState`` — per-conversation agent state (see
  ``state.py`` for the closed patch vocabulary).
* ``ClinicAgentJob`` — scheduled follow-up work (reminders, no-show
  follow-up, post-visit) waiting for a worker to send.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    and_,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import AppendOnlyCreatedAtMixin, TenantMixin, TimestampMixin


class Clinic(TenantMixin, TimestampMixin, Base):
    """One clinic per tenant (singleton-per-tenant provisioning)."""

    __tablename__ = "clinics"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_clinics_tenant"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    specialty: Mapped[str] = mapped_column(String(31), nullable=False, default="dental")
    timezone: Mapped[str] = mapped_column(String(63), nullable=False, default="Asia/Riyadh")
    currency: Mapped[str] = mapped_column(String(7), nullable=False, default="SAR")
    # The clinic's country (ISO-ish code from countries.COUNTRY_OPTIONS —
    # target markets only, no Egypt). The agent's dialect FOLLOWS the
    # country (see countries.apply_country): Saudi Arabia → Saudi
    # dialect, UAE → Emirati, Qatar/Kuwait → Gulf, US/UK/DE/FR → English.
    # Default country for a new clinic is Saudi Arabia.
    country: Mapped[str] = mapped_column(String(7), nullable=False, default="sa")
    # Dialect of the agent's replies, DERIVED from ``country`` — never
    # set directly (PATCH /clinics/{id} and PATCH /api/agent/config no
    # longer accept it). "saudi" (default) / "emirati" / "gulf". The
    # legacy "egyptian" value still exists in prompts.py but is never
    # offered anywhere and no code path sets it anymore.
    dialect: Mapped[str] = mapped_column(String(15), nullable=False, default="saudi")
    # Response language: "ar" | "en" | "auto" (patient's language).
    response_language: Mapped[str] = mapped_column(String(7), nullable=False, default="ar")
    greeting: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Merchant-owned voice (tone, dialect, clinic name) — rides AFTER the
    # base rules in the composed system prompt. Never holds rules.
    persona_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    show_prices: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    handoff_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The clinic's own model choice (PATCH /api/agent/config): a model id
    # from llm.ALLOWED_MODEL_IDS, e.g. "anthropic/claude-sonnet-5.5".
    # NULL = platform default (LLM_MODEL env var). A Claude id with no
    # direct Anthropic key still works — it goes through the gateway.
    llm_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Booking-deposit rule, same authority semantics as the store's
    # deposit_policy: null = unpublished (not zero); only type "none" is an
    # explicit no-deposit decision. Shape: {"deposit_type","deposit_value",
    # "currency","calculation_base","minimum_deposit","maximum_deposit"}.
    deposit_policy: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Working hours: [{"weekday": 0-6 (Mon=0), "open": "09:00", "close": "17:00"}].
    working_hours: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Branches: [{"name","address","phone","parking"}].
    branches: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    insurance: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    payment_methods: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Policy texts: {"cancellation": "...", "no_show": "...", ...}.
    policies: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(15), nullable=False, default="active")
    # --- dashboard settings (Base44 Clinic fields ported, P0-6) ---------
    # WhatsApp routing AND the worker's send number (review-2 item 6):
    # the phone-number id saved here is what the delivery worker sends
    # from (``worker.whatsapp_connection_status``) — it is not display
    # metadata the worker ignores. The access TOKEN is never stored
    # here (or returned by any endpoint) — it lives in the channel
    # Integration credentials / env secrets. If this number disagrees
    # with the number those credentials carry, the channel reports
    # ``number_mismatch`` and the worker sends nothing until they agree.
    whatsapp_phone_number_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    whatsapp_display: Mapped[str | None] = mapped_column(String(255), nullable=True)
    booking_link_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    retention_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    group_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size: Mapped[str] = mapped_column(String(15), nullable=False, default="solo")
    plan: Mapped[str] = mapped_column(String(15), nullable=False, default="standard")
    slug: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Enabled dashboard modules (registry ids, e.g. reminders/waitlist)
    # and per-module settings, e.g. {"live_booking": {"slot_minutes": 30}}.
    modules: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    module_settings: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Agent usage limits, e.g. {"max_bot_msgs_per_conversation_per_day":
    # 40, "llm_daily_budget_usd": 3} — the dashboard's LLM budget guardrail.
    limits: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    sheet_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    storage_adapter: Mapped[str] = mapped_column(String(31), nullable=False, default="embedded")


class ClinicService(TenantMixin, TimestampMixin, Base):
    """One bookable service (flat price — no tiers, no stock)."""

    __tablename__ = "clinic_services"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[float | None] = mapped_column(Numeric(14, 2), nullable=True)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    prep_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    aftercare: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Doctors who offer this service (UUID strings). Empty = every active
    # doctor of the clinic. Keeps get_service_details honest about who
    # actually performs the service.
    doctor_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    photo_keys: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class Doctor(TenantMixin, TimestampMixin, Base):
    """One doctor of the clinic, with their own hours and days off."""

    __tablename__ = "doctors"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str | None] = mapped_column(String(127), nullable=True)
    specialty: Mapped[str | None] = mapped_column(String(127), nullable=True)
    # Per-doctor hours, same shape as Clinic.working_hours; empty = clinic hours.
    working_hours: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Days off as ISO dates: ["2026-12-25", ...].
    days_off: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Patient(TenantMixin, TimestampMixin, Base):
    """A patient, identified by the phone bound to the conversation."""

    __tablename__ = "patients"
    __table_args__ = (UniqueConstraint("tenant_id", "phone", name="uq_patients_tenant_phone"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="SET NULL"), nullable=True
    )
    phone: Mapped[str] = mapped_column(String(31), nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    visits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_visit: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class Appointment(TenantMixin, TimestampMixin, Base):
    """One appointment.

    Status vocabulary: requested (booking request, no confirmed slot) |
    confirmed | cancelled | completed | no_show | rescheduled.
    """

    __tablename__ = "appointments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False
    )
    patient_phone: Mapped[str] = mapped_column(String(31), nullable=False)
    patient_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    doctor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("doctors.id", ondelete="SET NULL"), nullable=True
    )
    doctor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    service_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinic_services.id", ondelete="SET NULL"), nullable=True
    )
    service_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    price: Mapped[float | None] = mapped_column(Numeric(14, 2), nullable=True)
    # NULL for a booking REQUEST (no confirmed slot yet — see
    # submit_booking_request); set for every confirmed appointment.
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(31), nullable=False, default="confirmed")
    source: Mapped[str] = mapped_column(String(31), nullable=False, default="agent")
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    preferred_time: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Deterministic idempotency key of the booking draft that committed
    #: this appointment (report §10 item 4). A retried commit looks the
    #: appointment up by this key instead of booking twice. NULL for
    #: staff-created / request rows.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: Idempotency key of the last dashboard reschedule
    #: (``POST /api/appointments/{id}/reschedule``). A retried reschedule
    #: carrying the same key returns the already-moved row instead of
    #: moving it again. NULL when no key was supplied.
    reschedule_idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


class ClinicLlmKey(TenantMixin, TimestampMixin, Base):
    """One encrypted LLM API key per tenant (clinic admin supplied).

    The key itself is NEVER stored in plaintext: ``encrypted_key`` holds
    the v1 envelope (nonce + HMAC tag + ciphertext, base64) produced by
    ``app.modules.ai.agents.clinic.llm_keys.encrypt_llm_key`` from a key
    derived server-side from ``AUTH_SECRET`` — so a database dump alone
    does not reveal it. ``key_hint`` is only the last 4 characters, for
    the ``GET /api/settings/llm-key/status`` endpoint; the full key is
    never returned by any endpoint, never logged, and never appears in
    an error message. One row per tenant (one clinic per tenant, v1);
    deleting the row falls the agent back to the ``LLM_API_KEY`` env var.
    """

    __tablename__ = "clinic_llm_keys"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_clinic_llm_keys_tenant"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False
    )
    encrypted_key: Mapped[str] = mapped_column(Text, nullable=False)
    key_hint: Mapped[str] = mapped_column(String(8), nullable=False, default="")


#: Double-booking backstop: one confirmed/requested appointment per
#: (clinic, doctor, start time). The advisory lock in the booking tools
#: serializes the check+insert; this index is the hard guarantee when
#: two turns slip through anyway (and the reason the tools catch
#: IntegrityError and return `slot_taken` with alternatives instead of
#: crashing). Requests with no slot (starts_at NULL) never collide —
#: Postgres and SQLite both treat NULLs as distinct here.
Index(
    "uq_appointments_doctor_slot",
    Appointment.clinic_id,
    Appointment.doctor_id,
    Appointment.starts_at,
    unique=True,
    postgresql_where=and_(
        Appointment.status.in_(("confirmed", "requested")),
        Appointment.starts_at.is_not(None),
    ),
    sqlite_where=and_(
        Appointment.status.in_(("confirmed", "requested")),
        Appointment.starts_at.is_not(None),
    ),
)

#: Idempotency backstop (report §10 item 4): one confirmed appointment
#: per code-generated draft key. A retried commit converges on the
#: existing row instead of booking twice.
Index(
    "uq_appointments_idempotency_key",
    Appointment.clinic_id,
    Appointment.idempotency_key,
    unique=True,
    postgresql_where=Appointment.idempotency_key.is_not(None),
    sqlite_where=Appointment.idempotency_key.is_not(None),
)


class WaitlistEntry(TenantMixin, TimestampMixin, Base):
    """A patient waiting for a freed slot (``slot.freed`` offers it on)."""

    __tablename__ = "waitlist_entries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False
    )
    patient_phone: Mapped[str] = mapped_column(String(31), nullable=False)
    patient_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    service_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinic_services.id", ondelete="SET NULL"), nullable=True
    )
    doctor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("doctors.id", ondelete="SET NULL"), nullable=True
    )
    preferred_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(31), nullable=False, default="waiting")


class ClinicPlaybook(TenantMixin, TimestampMixin, Base):
    """The clinic's written answer for a recurring patient problem.

    NEVER medical content (see ``tools/playbook.py``): a playbook answers
    practical problems (prep, what to bring, appointment confusion).
    Medical questions hand over instead.
    """

    __tablename__ = "clinic_playbooks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    problem: Mapped[str] = mapped_column(Text, nullable=False)
    steps: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    escalate_when: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class ClinicKnowledgeItem(TenantMixin, TimestampMixin, Base):
    """One published clinic fact (FAQ / policy), quotable by the agent.

    ``source_type``: "policy" | "faq" | "info". ``source_ref`` is the
    policy topic for policies (``hours`` / ``location`` / ``doctors`` /
    ``services`` / ``prices`` / ``booking`` / ``cancellation`` /
    ``deposit`` / ``insurance`` / ``preparation``). Only
    ``visibility="customer_facing"`` rows ever reach the model.
    """

    __tablename__ = "clinic_knowledge_items"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[str] = mapped_column(String(31), nullable=False, default="info")
    source_ref: Mapped[str | None] = mapped_column(String(63), nullable=True)
    visibility: Mapped[str] = mapped_column(String(31), nullable=False, default="customer_facing")


class ConversationAgentState(TenantMixin, TimestampMixin, Base):
    """Per-conversation agent state (see ``state.py``).

    ``shown_services`` / ``sent_media`` are append-only lists the model
    patch may extend. ``pending_booking`` (the booking being collected)
    and ``last_appointment_id`` (the appointment in focus) are set
    server-side only — never by a model patch.
    """

    __tablename__ = "conversation_agent_states"
    __table_args__ = (
        UniqueConstraint("tenant_id", "conversation_id", name="uq_agent_state_tenant_conversation"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    state: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    shown_services: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    sent_media: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    pending_booking: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_appointment_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ClinicAgentJob(AppendOnlyCreatedAtMixin, TenantMixin, Base):
    """Scheduled follow-up work for one appointment (reminder / follow-up).

    Kinds: ``booking_confirmation`` (right after booking) |
    ``reminder_24h`` | ``reminder_2h`` | ``no_show_followup`` |
    ``post_visit`` | ``review_request``. A worker drains ``pending`` rows
    whose ``run_at`` passed; this assembly ships the enqueue side only.
    """

    __tablename__ = "clinic_agent_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(31), nullable=False)
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("appointments.id", ondelete="CASCADE"), nullable=True
    )
    patient_phone: Mapped[str] = mapped_column(String(31), nullable=False)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(31), nullable=False, default="pending")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Retry bookkeeping (dashboard jobs.server.js parity: 3 attempts, then
    # failed; backoff 5m → 30m → 2h). ``attempts`` counts runs, not enqueues.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # P1-5: when this runner claimed the job (``status='running'``). The
    # claim is a lease, not a permanent state — a runner that dies after
    # claiming leaves the row 'running', and a later run may reclaim it
    # once ``claimed_at`` is older than JOB_CLAIM_LEASE_MIN. NULL unless
    # the job is currently claimed.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LlmUsage(TenantMixin, AppendOnlyCreatedAtMixin, Base):
    """One LLM usage record (dashboard ``LlmUsage`` entity).

    The dashboard's daily-spend guardrail and reports read today's rows
    for the clinic (``spend_today`` = SUM(cost_usd) WHERE date = today).
    ``cost_usd`` is an estimate from the token counts (same 6e-7/token
    factor the dashboard's orchestrator used for characters); it is a
    budget signal, not a provider invoice.
    """

    __tablename__ = "llm_usage"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=True
    )
    date: Mapped[str] = mapped_column(String(10), nullable=False)  # YYYY-MM-DD
    purpose: Mapped[str] = mapped_column(String(63), nullable=False, default="chat")
    model: Mapped[str | None] = mapped_column(String(127), nullable=True)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Numeric(14, 6), nullable=False, default=0)
