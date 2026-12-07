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
    # Booking autonomy (P1-15): "auto_book" (default — the agent books
    # on patient confirmation), "approve_first" (a confirmed draft
    # waits for staff approval instead of committing), "request_only"
    # (the agent only records a booking request; staff confirm it).
    booking_autonomy: Mapped[str] = mapped_column(String(15), nullable=False, default="auto_book")
    # Shadow mode (P2-7): when True the agent drafts replies but never
    # sends them — a human sends, and the draft is scored (see
    # shadow.py). Pre-launch validation on real traffic.
    shadow_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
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
    #: Client idempotency key of the create call (desktop outbox replay):
    #: a retried ``POST /api/clinics/{id}/services`` carrying the same
    #: key returns the already-created row instead of a second service.
    #: NULL for rows created by the web dashboard / seeding.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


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
    #: Client idempotency key of the create call (desktop outbox replay),
    #: same contract as ``ClinicService.idempotency_key``.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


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
    #: Client idempotency key of the create call (desktop outbox replay):
    #: a retried ``POST /api/patients`` carrying the same key returns the
    #: already-created row (200) instead of a second patient. NULL for
    #: rows created by the web dashboard / the agent. (The phone-unique
    #: 409 stays the guard for callers that send no key.)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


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
    #: Idempotency key of the last ``PATCH /api/appointments/{id}`` call
    #: (desktop outbox replay). A retried PATCH carrying the same key
    #: returns the current row without re-applying the change — so a
    #: lost reply can never double-fire the cancel / no-show side
    #: effects. Holds only the most recent key; a later PATCH with a
    #: different key applies normally and overwrites it.
    patch_idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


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
#: existing row instead of booking twice. The index is partial on the
#: slot-occupying statuses (the same set as
#: ``booking_validation.SLOT_OCCUPYING_STATUSES`` and the
#: ``uq_appointments_doctor_slot`` index): a CANCELLED row must not
#: keep its key — the draft key is deterministic (same proposal →
#: same key), so after a cancellation the patient re-proposing the
#: same slot reuses the cancelled row's key, and the insert used to
#: collide with it and report a free slot as ``slot_taken`` (live bug
#: 2026-12-07, trace 7ac98fa1). A live row still collides: two
#: confirmed/requested bookings with one key cannot exist.
Index(
    "uq_appointments_idempotency_key",
    Appointment.clinic_id,
    Appointment.idempotency_key,
    unique=True,
    postgresql_where=and_(
        Appointment.status.in_(("confirmed", "requested")),
        Appointment.idempotency_key.is_not(None),
    ),
    sqlite_where=and_(
        Appointment.status.in_(("confirmed", "requested")),
        Appointment.idempotency_key.is_not(None),
    ),
)


class SyncDeletion(TenantMixin, Base):
    """Tombstone for a hard-deleted row, so the desktop delta sync can
    learn a row vanished.

    Services, doctors, staff memberships, invitations and jobs are HARD
    deleted (no soft-delete flag, no ``updated_at`` left behind), so a
    ``since`` filter alone can never surface them. Every delete path
    for those resources inserts one row here, in the same transaction
    as the delete (see ``record_sync_deletion``); ``GET /api/sync/delta``
    returns the ids whose ``deleted_at`` is at/after the watermark.
    A row that is deleted and later re-created gets a NEW id, so the
    unique (tenant, resource, resource_id) can never collide with a
    live row. Rows are never pruned by the API — the desktop keeps its
    watermark, and a tombstone older than any live watermark is dead
    weight the desktop simply never asks for.
    """

    __tablename__ = "sync_deletions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "resource", "resource_id",
            name="uq_sync_deletions_tenant_resource_id",
        ),
        Index("ix_sync_deletions_tenant_deleted", "tenant_id", "deleted_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: Which resource vanished: "services" | "doctors" | "staff" |
    #: "invitations" | "jobs" — the same keys ``GET /api/sync/delta``
    #: returns under ``deleted``.
    resource: Mapped[str] = mapped_column(String(31), nullable=False)
    #: The deleted row's id (for "staff" this is the membership id —
    #: the ``id`` in the ``GET /api/staff`` shape, not the user id).
    resource_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


async def record_sync_deletion(session, tenant_id: uuid.UUID, resource: str, resource_id: uuid.UUID) -> None:
    """Insert a tombstone for a hard delete, in the same transaction as
    the delete itself (the caller commits). A tombstone that is already
    there — e.g. the clinic-settings replace deleting a service the
    dashboard already deleted — is left alone, never an error. The
    unique index is the backstop for a cross-transaction race, which
    cannot happen through the API: a row can only be deleted once
    (a second delete 404s before reaching here).
    """
    from sqlalchemy import select as _select

    existing = (
        await session.execute(
            _select(SyncDeletion).where(
                SyncDeletion.tenant_id == tenant_id,
                SyncDeletion.resource == resource,
                SyncDeletion.resource_id == resource_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return
    session.add(
        SyncDeletion(tenant_id=tenant_id, resource=resource, resource_id=resource_id)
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
    #: Client idempotency key of the create call (desktop outbox replay),
    #: same contract as ``Patient.idempotency_key``.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


#: Idempotency backstops for the desktop outbox replay keys (same
#: pattern as the booking key above): one row per (tenant, key) per
#: resource. The endpoints look the key up before inserting, so these
#: indexes only fire on a race — the handler then re-reads and returns
#: the existing row instead of a 500.
for _model, _name in (
    (Patient, "uq_patients_idempotency_key"),
    (ClinicService, "uq_clinic_services_idempotency_key"),
    (Doctor, "uq_doctors_idempotency_key"),
    (WaitlistEntry, "uq_waitlist_entries_idempotency_key"),
):
    Index(
        _name,
        _model.tenant_id,
        _model.idempotency_key,
        unique=True,
        postgresql_where=_model.idempotency_key.is_not(None),
        sqlite_where=_model.idempotency_key.is_not(None),
    )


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
    # Knowledge versioning (P2-2): when this item takes effect; the
    # newest effective item per topic wins, older ones are superseded.
    effective_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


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


class ClinicAgentJob(TenantMixin, TimestampMixin, Base):
    """Scheduled follow-up work for one appointment (reminder / follow-up).

    Kinds: ``booking_confirmation`` (right after booking) |
    ``reminder_24h`` | ``reminder_2h`` | ``no_show_followup`` |
    ``post_visit`` | ``review_request``. A worker drains ``pending`` rows
    whose ``run_at`` passed; this assembly ships the enqueue side only.

    ``updated_at`` (TimestampMixin, not AppendOnlyCreatedAtMixin): a job
    is created once but its STATUS changes (pending → done / failed /
    cancelled) — the desktop delta sync reads those changes off
    ``updated_at``, so the column must move on every status flip.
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


class AgentTrace(TenantMixin, AppendOnlyCreatedAtMixin, Base):
    """One stored patient-agent turn trace (agent-thinking viewer).

    A full record of what the agent was told, what it checked, what it
    decided and why — written by ``run_clinic_turn`` for EVERY turn
    (see ``trace.py``), read back by ``GET /api/agent/traces``.

    PII: ``transcript`` holds the patient's own words and
    ``patient_phone`` holds their number, and ``tool_calls`` may hold
    other patients' names/phones only when a tool returned them (the
    agent never prints another patient's details — the verifier
    enforces that on the reply, but a tool RESULT can still name
    someone, e.g. a doctor). So traces are:

    * staff-only — the read API requires a dashboard Bearer <redacted>
      (``get_current_auth``) and is tenant-scoped (a row is returned
      only when ``tenant_id`` matches the caller's tenant; a foreign
      id answers 404, never 403-with-existence);
    * never public — no unauthenticated route, no public link, and the
      list serializer masks the phone (last 4 digits only); the full
      phone appears only on the single-trace detail read;
    * retained only as long as the clinic keeps data — see
      ``purge_old_traces`` in ``trace.py`` (default: the clinic's
      ``retention_days``, 30 days); image URLs are redacted to
      ``[image]`` before storage, so no signed provider URL is kept.
    """

    __tablename__ = "agent_traces"
    __table_args__ = (
        Index("ix_agent_traces_tenant_created", "tenant_id", "created_at"),
        Index("ix_agent_traces_conversation", "tenant_id", "conversation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clinic_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clinics.id", ondelete="CASCADE"), nullable=True
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    inbound_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    patient_phone: Mapped[str | None] = mapped_column(String(31), nullable=True)
    patient_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    channel: Mapped[str | None] = mapped_column(String(31), nullable=True)
    # The model that served the turn (clinic's own choice, else platform
    # default); None when the turn never reached a model call.
    model: Mapped[str | None] = mapped_column(String(127), nullable=True)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The exact messages sent to the model (system prompt first, then
    # system context lines, history, the patient message, tool calls +
    # tool results), image URLs redacted. JSON list of {role, content,
    # tool_calls?}.
    transcript: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Every tool call: {name, arguments, status, result?, error?}.
    tool_calls: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Every gate/verdict: {medical_gate?, image_gate?, grounding,
    # verifier, guardrail?, handover?, blocked_reason?, draft_commit?}.
    decisions: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Per-stage timings (turn stages + runner model_calls/tools), as
    # recorded on the TurnOutcome.
    timings: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # End-to-end latency breakdown (milliseconds) — see turn.py
    # build_latency_breakdown: queue wait, turn stages, per-attempt
    # model calls, tools, plus total_latency_ms and budget_status.
    # The ms-precision record of where the turn's time went; the
    # second-precision ``timings`` above is kept for the existing viewer.
    latency_breakdown: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Inbound received -> reply committed, in milliseconds. None when
    # the inbound timestamp was unknown (simulator / chat API turns).
    total_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Latency budget verdict: "ok" | "over_30s" | "over_60s" |
    # "unknown" (no inbound timestamp). A breach is observability only
    # — it never changed the reply.
    budget_status: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    # The model's own reasoning/thinking for this turn, verbatim, when
    # the provider returned it separately from the reply. None when no
    # call returned reasoning — the transcript's assistant turns are
    # the fallback record. Capped on write (see trace.py).
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The reply the patient got (None when withheld / handed over).
    reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Outcome summary for the list view: "replied" | "withheld" |
    # "handed_over" | "no_model" | "empty".
    outcome: Mapped[str] = mapped_column(String(31), nullable=False, default="replied")
