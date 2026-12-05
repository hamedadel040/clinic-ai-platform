"""CONVERSATIONS domain models — conversations, messages, assignments, ai_sessions.

All tables are tenant-scoped (TenantMixin first) so RLS policies and sharding
conventions apply uniformly. Cross-module FKs reference tenants.id, users.id and
customers.id only; the AI module owns the agents table, so ai_sessions.agent_id
is a plain UUID without a ForeignKey by design.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.model_kit import (
    AppendOnlyCreatedAtMixin,
    TenantMixin,
    TimestampMixin,
    WorkspaceScopeMixin,
)

# §156 lifecycle states — String values, never sa.Enum (migration-friendly).
CONVERSATION_STATUSES = frozenset(
    {"open", "waiting_customer", "waiting_human", "waiting_ai", "paused", "closed"}
)
# Legacy alias: rows (and API calls) written before §156 may carry "pending";
# it normalizes to "open" wherever the service reads or sets status.
CONVERSATION_STATUS_ALIASES = {"pending": "open"}


def normalize_conversation_status(status: str) -> str:
    """Map legacy 'pending' to 'open'; pass canonical values through."""
    return CONVERSATION_STATUS_ALIASES.get(status, status)


class Conversation(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    __tablename__ = "conversations"
    __table_args__ = (
        Index(
            "ix_conversations_tenant_status_last",
            "tenant_id",
            "status",
            "last_message_at",
        ),
        Index("ix_conversations_tenant_customer", "tenant_id", "customer_id"),
        # At most one open conversation per (tenant, customer, channel) —
        # prevents the select-then-insert duplicate-conversation race.
        Index(
            "uq_conversations_open_tenant_customer_channel",
            "tenant_id",
            "customer_id",
            "channel",
            unique=True,
            postgresql_where=text("status <> 'closed'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    # channel: whatsapp | instagram | messenger | telegram | webchat
    channel: Mapped[str] = mapped_column(String(31), nullable=False)
    # status (§156): open | waiting_customer | waiting_human | waiting_ai
    #              | paused | closed
    # legacy: "pending" is accepted as an alias of "open" on read/write
    # (normalize_conversation_status); the pre-§156 migration maps existing
    # 'pending' rows to 'open'. Width 31 fits the longest value.
    status: Mapped[str] = mapped_column(
        String(31), nullable=False, default="open", server_default="open"
    )
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # §30: the anchor for the channel's customer-service window. Distinct from
    # last_message_at, which also moves on OUTBOUND messages and therefore
    # cannot answer "when did the customer last write to us?".
    last_customer_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # §30: standing messaging state (open | template_only | ...). Kept so the
    # UI and the policy engine read the same value.
    messaging_policy_state: Mapped[str] = mapped_column(
        String(31), nullable=False, server_default="open"
    )
    unread_count: Mapped[int] = mapped_column(default=0, server_default="0")
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Store-wide list state (shared by every staff member; never sent to the provider).
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    muted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    marked_unread: Mapped[bool] = mapped_column(default=False, server_default="false")
    # §143: tombstone — soft-delete columns (privacy deletion).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    deletion_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)


class Message(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "channel_message_id",
            name="uq_messages_tenant_channel_message_id",
        ),
        Index(
            "ix_messages_tenant_conversation_created",
            "tenant_id",
            "conversation_id",
            "created_at",
        ),
        Index(
            "ix_messages_tenant_reply_to",
            "tenant_id",
            "reply_to_message_id",
        ),
        # The WhatsApp delivery worker's drain query: due outbound rows
        # for one tenant/channel by status, oldest first.
        Index(
            "ix_messages_outbound_drain",
            "tenant_id",
            "channel",
            "status",
            "created_at",
        ),
        # P1-5: one message per job. ``idempotency_key`` is ``job:<job id>``
        # for job sends (see app/routers/dashboard.py); the partial unique
        # index is the hard guarantee that two runners can never queue the
        # same job's message twice, even if a claim lease expires mid-run
        # and both runners send. NULL for every other message, which never
        # collides (Postgres and SQLite both treat NULLs as distinct).
        Index(
            "uq_messages_tenant_idempotency_key",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    # The SOURCE of this message — whatsapp | instagram | messenger | telegram
    # | webchat — stamped server-side from the conversation by add_message so
    # callers cannot lie. Denormalized from conversations.channel: per-message
    # channel analytics (which platform is most interactive) must not need a
    # join, and a customer may move channels between messages.
    channel: Mapped[str | None] = mapped_column(String(31))
    # direction: inbound | outbound
    direction: Mapped[str] = mapped_column(String(15), nullable=False)
    # sender_type: customer | agent | ai | system
    sender_type: Mapped[str] = mapped_column(String(15), nullable=False)
    sender_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Provider message id; unique per tenant for ingest idempotency.
    channel_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # P1-5: idempotency key of the producer that queued this message, e.g.
    # ``job:<job id>`` for a scheduled job send. Unique per tenant (partial
    # unique index, NULLs never collide): a retried or double-claimed job
    # converges on the existing row instead of queueing a second message.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(31), nullable=True)
    # §155 canonical content kind — ONE column every surface reads:
    # text | image | voice | video | file | location | contact
    #    | buttons | list | reaction | interactive | order | unsupported
    content_type: Mapped[str] = mapped_column(
        String(31), nullable=False, default="text", server_default="text"
    )
    # §155 threading: the message this one replies to (self-FK, SET NULL).
    reply_to_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    # §155 edit/delete tombstones (UI renders "edited"/"deleted" placeholders).
    edited: Mapped[bool] = mapped_column(default=False, server_default="false")
    deleted: Mapped[bool] = mapped_column(default=False, server_default="false")
    # §155 provider-specific extras (wamid, button payloads, quick replies) —
    # kept OUT of body so the canonical columns stay clean.
    provider_metadata: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    # §31: set when this outbound message was sent AS an approved template
    # (the only legal way to reach a customer outside the service window).
    # Recorded so the policy decision is auditable after the fact.
    template_name: Mapped[str | None] = mapped_column(String(127), nullable=True)
    template_vars: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    # Normalized provider payload.
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    # status: received | queued | sending | sent | delivered | read
    #       | unknown (send result lost — reconciled via provider events)
    #       | failed
    status: Mapped[str] = mapped_column(
        String(15), nullable=False, default="received", server_default="received"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # WhatsApp delivery worker: how many send attempts this queued
    # message has had, and when it may next be attempted (NULL = due
    # now). Also the claim stamp: while status is "sending",
    # next_attempt_at is the claim deadline — a row still "sending"
    # past it belongs to a worker that died mid-send and may be
    # reclaimed (see app/modules/conversations/worker.py).
    send_attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # §143: tombstone — soft-delete columns (privacy deletion).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    deletion_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: Client idempotency key of the staff-reply call that created this
    #: row (desktop outbox replay): a retried
    #: ``POST /api/conversations/{id}/messages`` carrying the same key
    #: returns the already-created message instead of a second one.
    #: NULL for inbound / agent / worker-created rows. ``updated_at``
    #: (TimestampMixin — this used to be created-at-only) must move on
    #: every status flip: the WhatsApp worker and the receipt path
    #: update status through Core UPDATEs, which never fire the ORM
    #: ``onupdate`` — those call sites stamp ``updated_at`` explicitly
    #: (see worker ``_settle`` / ``_claim`` and ingest
    #: ``apply_status_updates``), so the desktop delta sync sees
    #: sent → delivered → read transitions.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


#: Idempotency backstop for the staff-reply key (same pattern as the
#: booking key in the clinic models): one message per (tenant, key).
#: The endpoint looks the key up before inserting; this index only
#: fires on a race.
Index(
    "uq_messages_idempotency_key",
    Message.tenant_id,
    Message.idempotency_key,
    unique=True,
    postgresql_where=Message.idempotency_key.is_not(None),
    sqlite_where=Message.idempotency_key.is_not(None),
)


class Assignment(TenantMixin, AppendOnlyCreatedAtMixin, WorkspaceScopeMixin, Base):
    """Conversation assignment history — who was assigned and when."""

    __tablename__ = "assignments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    assigned_to_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assigned_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # status: active | released
    status: Mapped[str] = mapped_column(
        String(15), nullable=False, default="active", server_default="active"
    )


class AISession(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    __tablename__ = "ai_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    # AI module owns the agents table — no ForeignKey here by design.
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    model: Mapped[str | None] = mapped_column(String(127), nullable=True)
    context: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    token_usage: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )


class MessageTemplate(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    """Spec §31: first-class outbound template (WhatsApp HSM etc.).

    AI/Automation MUST reference an APPROVED template — never compose
    template-like content inline outside the 24h window.
    """

    __tablename__ = "message_templates"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(127))
    # allowed: draft | submitted | approved | rejected | paused | archived
    status: Mapped[str] = mapped_column(String(15), server_default="draft")
    language: Mapped[str] = mapped_column(String(15), server_default="ar")
    body_text: Mapped[str] = mapped_column(Text)
    variables: Mapped[list] = mapped_column(JSONB, server_default="[]")
    provider: Mapped[str] = mapped_column(String(31), server_default="whatsapp")
    provider_template_id: Mapped[str | None] = mapped_column(String(127))
    version: Mapped[int] = mapped_column(default=1)
    # UTILITY | MARKETING | AUTHENTICATION (WhatsApp). None for channels that have no categories.
    category: Mapped[str | None] = mapped_column(String(15))
    # Header / footer / buttons exactly as sent to the provider; [] means "just the body".
    components: Mapped[list] = mapped_column(JSONB, server_default="[]", default=list)
    # The provider's own words when it refused the template.
    rejection_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", "language", name="uq_templates_tenant_name_lang"),
        Index("ix_templates_tenant_status", "tenant_id", "status"),
    )


class TemplateApproval(TenantMixin, AppendOnlyCreatedAtMixin, WorkspaceScopeMixin, Base):
    __tablename__ = "template_approvals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("message_templates.id", ondelete="CASCADE")
    )
    # allowed: submitted | approved | rejected
    status: Mapped[str] = mapped_column(String(15), server_default="submitted")
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    reviewer: Mapped[str | None] = mapped_column(String(63))  # provider or staff


class Attachment(TenantMixin, AppendOnlyCreatedAtMixin, WorkspaceScopeMixin, Base):
    """Spec §33-34: durable media object — provider URLs are never the
    source of truth. scan/processing pipeline lands in the media worker."""

    __tablename__ = "attachments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL")
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="CASCADE")
    )
    storage_key: Mapped[str | None] = mapped_column(String(512))  # our S3 key
    provider_url: Mapped[str | None] = mapped_column(Text)  # expiring original
    mime_type: Mapped[str | None] = mapped_column(String(127))
    size: Mapped[int | None] = mapped_column()
    checksum: Mapped[str | None] = mapped_column(String(128))
    width: Mapped[int | None] = mapped_column()
    height: Mapped[int | None] = mapped_column()
    duration: Mapped[int | None] = mapped_column()  # seconds (audio/video)
    # allowed: pending | downloading | stored | scanned | failed
    scan_status: Mapped[str] = mapped_column(String(15), server_default="pending")
    # allowed: pending | processing | ready | failed
    processing_status: Mapped[str] = mapped_column(String(15), server_default="pending")
    # audio: spec §35
    transcription_status: Mapped[str | None] = mapped_column(String(15))
    transcript_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # §35: the transcript text itself. `transcript_id` is a pointer for a future
    # transcripts table; until that table exists the text has to live here or
    # the transcription is paid for and lost.
    transcript_text: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(15))
    # Outbound only (NULL for inbound media): what the agent sent this file as
    # (image | sticker | audio | video | document) and the name the customer sees.
    kind: Mapped[str | None] = mapped_column(String(15))
    filename: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        Index("ix_attachments_tenant_message", "tenant_id", "message_id"),
        Index("ix_attachments_tenant_conversation", "tenant_id", "conversation_id"),
    )


# ------------------------------------------- §36 Voice Gateway ----


class PhoneNumber(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    """§36: a phone number owned/rented by the tenant for voice calls.

    Routed to a conversation channel — inbound calls on this number
    open a CallSession linked to the conversation.
    """

    __tablename__ = "phone_numbers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # E.164 format: +9665XXXXXXXX
    number: Mapped[str] = mapped_column(String(20), nullable=False)
    provider: Mapped[str] = mapped_column(String(31))  # twilio | vonage | ...
    # allowed: pending | active | released
    status: Mapped[str] = mapped_column(String(15), server_default="pending")
    display_name: Mapped[str | None] = mapped_column(String(127))
    # webhook config for inbound calls
    voice_url: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("tenant_id", "number", name="uq_phone_numbers_tenant_number"),
    )


class Call(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    """§36: a voice call (inbound or outbound).

    A call may have multiple legs (transfers, forwarding). The call
    itself is the top-level entity; legs track individual connections.
    """

    __tablename__ = "calls"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    phone_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("phone_numbers.id", ondelete="SET NULL"), nullable=True
    )
    direction: Mapped[str] = mapped_column(String(15))  # inbound | outbound
    from_number: Mapped[str] = mapped_column(String(20))
    to_number: Mapped[str] = mapped_column(String(20))
    # allowed: ringing | in_progress | completed | failed | no_answer | busy
    status: Mapped[str] = mapped_column(String(15), server_default="ringing")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[int | None] = mapped_column()
    provider_call_id: Mapped[str | None] = mapped_column(String(255))  # provider's call id
    # recording + transcript (durable — §33-35)
    recording_url: Mapped[str | None] = mapped_column(Text)
    transcript: Mapped[str | None] = mapped_column(Text)
    transcript_status: Mapped[str | None] = mapped_column(String(15))  # pending | ready | failed

    __table_args__ = (
        Index("ix_calls_tenant_conversation", "tenant_id", "conversation_id"),
        Index("ix_calls_tenant_status", "tenant_id", "status"),
    )


class CallSession(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    """§36: an AI or IVR session within a call.

    A call may have multiple sessions (e.g., IVR menu → agent handoff).
    Each session tracks the AI agent or IVR flow that handled it.
    """

    __tablename__ = "call_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
    )
    # AI agent or IVR flow that handled this segment
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # AI module owns agents
    ivr_flow_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # allowed: active | completed | failed | transferred
    status: Mapped[str] = mapped_column(String(15), server_default="active")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_call_sessions_tenant_call", "tenant_id", "call_id"),)


class CallLeg(TenantMixin, AppendOnlyCreatedAtMixin, WorkspaceScopeMixin, Base):
    """§36: a single leg of a call (one endpoint connection).

    A call with a transfer has 2+ legs. Each leg tracks the individual
    connection's start/end, direction, and outcome.
    """

    __tablename__ = "call_legs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
    )
    # allowed: inbound | outbound | transfer
    leg_type: Mapped[str] = mapped_column(String(15))
    from_number: Mapped[str] = mapped_column(String(20))
    to_number: Mapped[str] = mapped_column(String(20))
    # allowed: ringing | answered | completed | failed | no_answer | busy
    status: Mapped[str] = mapped_column(String(15), server_default="ringing")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[int | None] = mapped_column()
    provider_leg_id: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (Index("ix_call_legs_tenant_call", "tenant_id", "call_id"),)


class SocialComment(TenantMixin, AppendOnlyCreatedAtMixin, WorkspaceScopeMixin, Base):
    """A public comment on the store's social posts (facebook/instagram).

    Deliberately NOT a Message: a comment is public interaction data, not a
    conversation turn — it pages nobody and never triggers an AI reply. It
    exists so the merchant's analyst can read what the public says about the
    store, per platform and per post. `customer_id` stays NULL until the
    commenter resolves to a known customer identity.
    """

    __tablename__ = "social_comments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # platform: facebook | instagram | messenger — the integration the comment
    # arrived through (the same signed webhook envelope carries them all).
    platform: Mapped[str] = mapped_column(String(31), nullable=False)
    comment_id: Mapped[str] = mapped_column(String(127), nullable=False)
    post_id: Mapped[str | None] = mapped_column(String(127))
    parent_comment_id: Mapped[str | None] = mapped_column(String(127))
    author_ref: Mapped[str | None] = mapped_column(String(127))
    author_name: Mapped[str | None] = mapped_column(String(255))
    body: Mapped[str | None] = mapped_column(Text)
    permalink: Mapped[str | None] = mapped_column(Text)
    like_count: Mapped[int] = mapped_column(default=0, server_default="0")
    # Meta's `user_likes`: the connected Page itself has liked this comment (Facebook only).
    page_liked: Mapped[bool] = mapped_column(default=False, server_default="false")
    # Platform time (when the comment was written), not our receipt time —
    # backfilled deliveries must land in the window they belong to.
    commented_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # allowed: visible | hidden | removed
    status: Mapped[str] = mapped_column(String(15), server_default="visible")
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id", ondelete="SET NULL"), nullable=True
    )
    # Moderation. A page reply is the store answering in public (it is also a row
    # here, so the thread reads in order); the three timestamps record what the
    # merchant did, and `moderated_by` who did it.
    username: Mapped[str | None] = mapped_column(String(255))
    is_page_reply: Mapped[bool] = mapped_column(default=False, server_default="false")
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    private_replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    moderated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "platform",
            "comment_id",
            name="uq_social_comments_tenant_platform_comment",
        ),
        Index("ix_social_comments_tenant_platform_time", "tenant_id", "platform", "commented_at"),
        Index("ix_social_comments_tenant_post", "tenant_id", "post_id"),
    )


class SocialPost(TenantMixin, AppendOnlyCreatedAtMixin, WorkspaceScopeMixin, Base):
    """One of the store's own posts on facebook/instagram.

    Either synced from the platform (`publish_status` NULL) or published from
    the inbox (draft -> publishing -> published | failed). Comments reference it
    by (platform, post_id) so the thread always has its post beside it.
    """

    __tablename__ = "social_posts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    platform: Mapped[str] = mapped_column(String(31), nullable=False)
    post_id: Mapped[str] = mapped_column(String(127), nullable=False)
    caption: Mapped[str | None] = mapped_column(Text)
    media_url: Mapped[str | None] = mapped_column(Text)
    thumbnail_url: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str | None] = mapped_column(String(24))
    permalink: Mapped[str | None] = mapped_column(Text)
    like_count: Mapped[int] = mapped_column(default=0, server_default="0")
    comments_count: Mapped[int] = mapped_column(default=0, server_default="0")
    shares_count: Mapped[int] = mapped_column(default=0, server_default="0")
    comments_enabled: Mapped[bool] = mapped_column(default=True, server_default="true")
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publish_status: Mapped[str | None] = mapped_column(String(15))
    publish_error: Mapped[str | None] = mapped_column(Text)
    #: A story's metrics as Meta sent them (field ``story_insights``), keyed by metric name. A
    #: value of -1 means "fewer than five", so the numbers are kept verbatim rather than cleaned:
    #: the screen is what decides to write «أقل من ٥» instead of a negative number.
    insights: Mapped[dict | None] = mapped_column(JSONB)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "platform", "post_id", name="uq_social_posts_tenant_platform_post"
        ),
        Index("ix_social_posts_tenant_platform_time", "tenant_id", "platform", "posted_at"),
    )


class PageActivity(TenantMixin, AppendOnlyCreatedAtMixin, WorkspaceScopeMixin, Base):
    """One thing that happened on the store's Page, as the webhook reported it.

    The Facebook channel's notifications screen used to be rebuilt in the browser from the post
    list, with the read mark in ``localStorage`` — so it knew nothing about a new post, an edited
    post, a deleted post, a reaction or a video, and one staff member reading a notification left
    it unread on every other device. This table is the durable record the webhook writes and the
    screen reads, so read state is per tenant and shared.

    ``dedup_key`` is the identity of the event as Meta described it (kind + object + the timestamp
    Meta sent). A delivery Meta retries — which it does for up to seven days — updates the row
    instead of adding a second notification.
    """

    __tablename__ = "page_activity"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: facebook | instagram — the channel the event belongs to, so one screen can filter.
    channel: Mapped[str] = mapped_column(String(31), nullable=False)
    #: mention | post | post_edit | post_delete | reaction | share | video | comment
    kind: Mapped[str] = mapped_column(String(31), nullable=False)
    #: The Meta object the event is about (post id, comment id, video id). Never empty.
    object_id: Mapped[str] = mapped_column(String(127), nullable=False)
    #: The post a comment/reaction belongs to, when the event carries one.
    parent_id: Mapped[str | None] = mapped_column(String(127))
    #: Who caused it, as Meta named them. A mention arrives with ids only.
    actor_name: Mapped[str | None] = mapped_column(String(255))
    actor_id: Mapped[str | None] = mapped_column(String(127))
    #: One line the screen can show without asking Meta anything.
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    #: The change as received, so a replayed or re-read event never loses detail.
    payload: Mapped[dict | None] = mapped_column(JSONB)
    #: Platform time, not our receipt time: a retried delivery lands in the minute it happened.
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    #: When staff read it. NULL means unread — one row, every device.
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dedup_key: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "dedup_key", name="uq_page_activity_tenant_dedup"),
        Index("ix_page_activity_tenant_channel_time", "tenant_id", "channel", "occurred_at"),
        Index("ix_page_activity_tenant_unread", "tenant_id", "channel", "read_at"),
    )


#: WhatsApp Business App (coexistence) sync kinds. Meta calls the contacts one
#: ``smb_app_state_sync`` on the wire; we store the short name and translate in the adapter.
WHATSAPP_SYNC_CONTACTS = "contacts"
WHATSAPP_SYNC_HISTORY = "history"
WHATSAPP_SYNC_TYPES = frozenset({WHATSAPP_SYNC_CONTACTS, WHATSAPP_SYNC_HISTORY})

#: The lifecycle of ONE sync kind for ONE connection. Meta allows each kind to be requested once
#: per onboarding, inside a 24-hour window, and re-requesting means offboarding and re-linking —
#: so every state here has to be durable, never inferred from a message arriving.
WHATSAPP_SYNC_STATES = frozenset(
    {
        "pending",  # decided, not sent yet
        "requested",  # Meta accepted the request and returned a request_id
        "in_progress",  # chunks/batches are arriving
        "completed",  # Meta reported progress 100 (history) or the sync finished
        "not_shared",  # the merchant declined history sharing (Meta error 2593109)
        "failed",  # Meta refused the request; only a re-link can retry
        "expired",  # the 24-hour window closed before the request was sent
    }
)


class WhatsAppContactTombstone(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    """A contact removal Meta told us about, kept even when we never held that contact.

    ``smb_app_state_sync`` carries the initial snapshot and every later add/update/remove, and
    batches arrive out of order. A removal that arrives before the add it refers to used to be
    dropped ("no such customer"), so the add then created a contact the merchant had already
    deleted — and the merchant's next message went to someone who had been removed from their
    address book. One row per (tenant, number, handle) is the smallest thing that makes a removal
    durable: an add older than ``removed_at`` is ignored, a newer add clears the row.
    """

    __tablename__ = "whatsapp_contact_tombstones"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "phone_number_id",
            "external_id",
            name="uq_whatsapp_contact_tombstones_tenant_number_handle",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    phone_number_id: Mapped[str] = mapped_column(String(32), nullable=False)
    #: The phone or BSUID the removal named, as Meta sent it.
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    removed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WhatsAppSyncRun(TenantMixin, TimestampMixin, WorkspaceScopeMixin, Base):
    """One WhatsApp Business App data-sync request: contacts or chat history.

    Coexistence is not just "the number works both ways". Meta moves the app's contacts and up to
    180 days of chat history to the partner through ``POST /{phone-number-id}/smb_app_data``, and
    the merchant's consent to that transfer is time-boxed: both requests must be sent within 24
    hours of onboarding, and each may be sent ONCE. A second request is not a retry — it needs an
    offboarding and a fresh link. That is why this is a table and not a Redis flag: losing the
    ``request_id`` means losing the ability to follow the transfer, and re-sending by accident is
    the failure the merchant cannot undo.

    ``onboarding_epoch`` is what makes "once per connection" real. It is stamped when the number
    proved coexistence, so a re-linked number legitimately starts a new run while a retried
    webhook, a restarted worker or a second request in the same connection all hit the same row.
    """

    __tablename__ = "whatsapp_sync_runs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "phone_number_id",
            "sync_type",
            "onboarding_epoch",
            name="uq_whatsapp_sync_runs_tenant_number_type_epoch",
        ),
        Index(
            "ix_whatsapp_sync_runs_tenant_number",
            "tenant_id",
            "phone_number_id",
            "sync_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    phone_number_id: Mapped[str] = mapped_column(String(32), nullable=False)
    waba_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: contacts | history
    sync_type: Mapped[str] = mapped_column(String(31), nullable=False)
    #: The connection this run belongs to (see the class docstring).
    onboarding_epoch: Mapped[str] = mapped_column(String(64), nullable=False)
    #: pending | requested | in_progress | completed | not_shared | failed | expired
    state: Mapped[str] = mapped_column(
        String(31), nullable=False, default="pending", server_default="pending"
    )
    #: Meta's handle for THIS transfer — the only way to follow its progress.
    request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: When we sent the request. Also the audit trail for "was it inside the 24h window".
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: onboarding_completed_at + 24h: after this Meta no longer accepts a first request.
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: 0-100 as Meta reports it. 100 means the whole transfer is done.
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: per-phase bookkeeping: {"0": {"chunks": 3, "last_order": 7}, ...}
    phases: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    #: How many webhook batches/chunks this run has already accepted (dedupe evidence).
    chunks_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Rows this run actually wrote — the number the settings screen shows.
    messages_stored: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    #: Why it failed, in the shop's language: Meta's code plus our reading of it.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
