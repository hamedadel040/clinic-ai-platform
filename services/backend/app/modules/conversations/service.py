"""CONVERSATIONS service — the conversation/message core.

Durable ingest rule: the message row is written FIRST; the outbox/stream entry
is a trigger. Duplicate channel_message_id → return the existing row (idempotent
ingest at the service level as well as the DB unique constraint).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.consent import MARKETING_PURPOSE, evaluate_outbound_consent
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.guardrails import AI_SENDER_TYPES, default_guardrail
from app.modules.conversations.media import MediaService, MediaStorage
from app.modules.conversations.models import (
    CONVERSATION_STATUSES,
    Assignment,
    Attachment,
    Conversation,
    Message,
    normalize_conversation_status,
)
from app.modules.conversations.policy import (
    AD_WINDOW_PREFIX,
    MessagingPolicyService,
    OutboundBlockedError,
    ad_window_state,
    template_language,
)


class ConversationService:
    @staticmethod
    async def get_or_create(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        customer_id: uuid.UUID,
        channel: str,
    ) -> Conversation:
        conversation = (
            await session.execute(
                select(Conversation)
                .where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.customer_id == customer_id,
                    Conversation.channel == channel,
                    Conversation.status != "closed",
                )
                .order_by(Conversation.last_message_at.desc().nullslast())
                .limit(1)
            )
        ).scalar_one_or_none()
        if conversation is None:
            conversation = Conversation(
                tenant_id=tenant_id, customer_id=customer_id, channel=channel
            )
            session.add(conversation)
            await session.flush()
        return conversation

    @staticmethod
    async def find_webchat_conversation(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        session_key: str,
    ) -> Conversation | None:
        """Find the active webchat conversation for a visitor session key."""
        from app.modules.customers.service import CustomerService

        customer = await CustomerService.find_by_identity(
            session, tenant_id, "webchat", session_key
        )
        if customer is None:
            return None
        return (
            await session.execute(
                select(Conversation)
                .where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.customer_id == customer.id,
                    Conversation.channel == "webchat",
                )
                .order_by(Conversation.last_message_at.desc().nullslast())
                .limit(1)
            )
        ).scalar_one_or_none()

    @staticmethod
    async def find_message(
        session: AsyncSession, tenant_id: uuid.UUID, message_id: uuid.UUID
    ) -> Message | None:
        """One message by id, or None. The read-only lookup callers need when an
        event names the message it carried.

        Deliberately does NOT scope by conversation: the caller owns that policy,
        because "is this message part of the conversation I am answering?" is the
        caller's question to answer, not this method's to assume.
        """
        return (
            await session.execute(
                select(Message).where(
                    Message.tenant_id == tenant_id,
                    Message.id == message_id,
                )
            )
        ).scalar_one_or_none()

    @staticmethod
    async def find_ai_reply(
        session: AsyncSession, tenant_id: uuid.UUID, inbound_message_id: uuid.UUID
    ) -> Message | None:
        """The AI outbound message already threaded to this inbound, or None.

        The duplicate-answer check reads THIS, not "any recent outbound": a
        human agent replying in parallel must not suppress the AI, and the AI
        must not suppress a human. Only ``sender_type='ai'`` rows threaded via
        ``reply_to_message_id`` count as "already answered".
        """
        return (
            await session.execute(
                select(Message)
                .where(
                    Message.tenant_id == tenant_id,
                    Message.reply_to_message_id == inbound_message_id,
                    Message.direction == "outbound",
                    Message.sender_type == "ai",
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    @staticmethod
    async def get(
        session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> Conversation:
        conversation = (
            await session.execute(
                select(Conversation).where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.id == conversation_id,
                )
            )
        ).scalar_one_or_none()
        if conversation is None:
            raise NotFoundError("conversation not found")
        return conversation

    @staticmethod
    async def add_message(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        conversation_id: uuid.UUID,
        direction: str,
        sender_type: str,
        body: str | None = None,
        media_url: str | None = None,
        media_type: str | None = None,
        channel_message_id: str | None = None,
        sender_user_id: uuid.UUID | None = None,
        payload: dict | None = None,
        content_type: str = "text",
        reply_to_message_id: uuid.UUID | None = None,
        provider_metadata: dict | None = None,
        template_name: str | None = None,
        template_vars: dict | None = None,
        media_storage: MediaStorage | None = None,
        # P1-5: producer idempotency key (e.g. ``job:<job id>``). A second
        # call carrying the same key returns the already-queued message
        # instead of queueing a duplicate — the same dedupe shape as
        # ``channel_message_id`` above, backed by the partial unique index
        # on (tenant_id, idempotency_key).
        # Desktop outbox replay key (staff replies only): a retried send
        # carrying the same key returns the already-created message.
        # Checked BEFORE the guardrail / window policy on purpose — a
        # replay must not 403 just because the 24h window has closed
        # since the first (successful) send.
        idempotency_key: str | None = None,
    ) -> Message:
        conversation = await ConversationService.get(session, tenant_id, conversation_id)
        if not body and not media_url and not template_name:
            raise ValidationError("message needs body, media or a template")

        if idempotency_key is not None:
            existing = (
                await session.execute(
                    select(Message).where(
                        Message.tenant_id == tenant_id,
                        Message.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing  # idempotent replay

        # §173: AI-authored content is checked HERE, at the boundary that
        # actually inserts an outbound message — not only inside AgentRunner.
        #
        # The runner evaluates the FULL chain (it has the run's tool results for
        # the factual constraint). This boundary applies the content-only checks
        # (validity, PII leakage, injection echo), which is what can be judged
        # without a run. Without this, any future producer that is not the runner
        # — a send tool, an AI campaign, a journey step — would bypass the
        # guardrail entirely simply by inserting a message directly.
        if direction == "outbound" and sender_type in AI_SENDER_TYPES and body:
            verdict = default_guardrail().evaluate(body, {})
            if verdict.decision != "allow":
                raise OutboundBlockedError(
                    f"AI output blocked by guardrail: {verdict.reason}",
                    details={
                        "conversation_id": str(conversation_id),
                        "guardrail_decision": verdict.decision,
                        "guardrail_reason": verdict.reason,
                        "guardrail_checks": verdict.checks,
                    },
                )

        # §30-31: EVERY outbound producer (human composer, AI auto-reply,
        # automation, journeys, campaigns) funnels through here, so this is the
        # only place the channel policy has to be enforced. Outside the
        # customer-service window an approved template is mandatory — without
        # this the provider silently rejects the send and the agent believes
        # the customer was answered.
        decision = None
        if direction == "outbound":
            decision = await MessagingPolicyService.evaluate_for_conversation(
                session,
                tenant_id,
                conversation,
                template_name=template_name,
                # The language the adapter will really send. Checking another one would approve
                # (or block) the wrong template: Meta reviews every language on its own.
                language=template_language(template_vars),
                sender_type=sender_type,
            )
            if not decision.allowed:
                raise OutboundBlockedError(
                    decision.reason,
                    details={
                        "conversation_id": str(conversation_id),
                        "channel": conversation.channel,
                        "requires_template": decision.requires_template,
                        "window_expires_at": (
                            decision.window_expires_at.isoformat()
                            if decision.window_expires_at
                            else None
                        ),
                    },
                )

        # §32: consent is per (customer, channel, purpose) and append-only, but
        # this generic path is TRANSACTIONAL by construction — it has no purpose
        # argument, so it cannot express marketing and there is nothing for a
        # caller to forget. Promotional sends go through
        # `add_promotional_message`, the single door that always runs the gate.
        # (A model that cannot tell a promotion from a shipping notice cannot be
        # made safe by a *default*; it is made safe by having one door.)

        if channel_message_id is not None:
            existing = (
                await session.execute(
                    select(Message).where(
                        Message.tenant_id == tenant_id,
                        Message.channel_message_id == channel_message_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing  # idempotent ingest

        if idempotency_key is not None:
            existing = (
                await session.execute(
                    select(Message).where(
                        Message.tenant_id == tenant_id,
                        Message.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing  # idempotent re-send: the job already queued this message

        message = Message(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            direction=direction,
            sender_type=sender_type,
            sender_user_id=sender_user_id,
            body=body,
            media_url=media_url,
            media_type=media_type,
            channel_message_id=channel_message_id,
            # P1-5: the producer's idempotency key (NULL for ordinary
            # messages); the partial unique index refuses a second row
            # with the same key, so a duplicate send fails instead of
            # queueing twice. Also the desktop outbox replay key
            # (staff replies only) — the same index is the backstop
            # for a race past the lookup above.
            idempotency_key=idempotency_key,
            # Source of truth for "which platform sent this message" — stamped
            # SERVER-SIDE from the conversation, so no caller can claim a
            # channel the message did not arrive on. Per-message channel
            # analytics (which platform is most interactive) read this column.
            channel=conversation.channel,
            payload=payload or {},
            # §155 canonical columns.
            content_type=content_type,
            reply_to_message_id=reply_to_message_id,
            provider_metadata={
                **(provider_metadata or {}),
                # The send is legal only because a person wrote it inside the longer window,
                # so the worker must tag it HUMAN_AGENT or the provider will refuse it.
                **({"human_agent": True} if decision is not None and decision.human_agent else {}),
            },
            template_name=template_name,
            template_vars=template_vars or {},
            status="received" if direction == "inbound" else "queued",
        )
        session.add(message)
        now = datetime.now(UTC)
        conversation.last_message_at = now
        if direction == "inbound":
            # §30: the window anchor. Only INBOUND moves it — last_message_at
            # also moves on outbound and would keep the window open forever.
            conversation.last_customer_message_at = now
            conversation.unread_count += 1
            if (provider_metadata or {}).get("from_ad"):
                # The customer arrived from a Click-to-Messenger / Click-to-Direct ad: Meta keeps
                # the standard window open for 7 days from this message.
                conversation.messaging_policy_state = ad_window_state(now)
        elif decision is not None:
            # Record the standing so the UI and the policy engine agree. An ad marker is kept:
            # overwriting it would drop the longer window the ad opened.
            if not str(conversation.messaging_policy_state or "").startswith(AD_WINDOW_PREFIX):
                conversation.messaging_policy_state = (
                    "template_only" if decision.requires_template else "open"
                )
        # §46: an agent or AI reply satisfies the first-response SLA. A no-op
        # when no SLA is running, and only for real replies — a system message
        # must not stop the clock.
        if direction == "outbound" and sender_type in ("agent", "ai"):
            from app.modules.operations.sla import SlaService

            await SlaService.mark_met(session, tenant_id, conversation_id=conversation_id)
        await session.flush()
        # §33-34: capture inbound media to durable storage NOW, while the
        # provider URL is still valid (they expire within hours). Placed after
        # the flush so message.id exists, and after the channel_message_id
        # dedupe above so a re-delivered webhook never re-fetches.
        #
        # Synchronous on purpose: this is the single choke point every inbound
        # message passes through, so a producer cannot forget to capture media.
        # Outbound media is ours already and is skipped.
        if direction == "inbound" and media_url:
            await MediaService.ingest_inbound_media(
                session,
                tenant_id,
                message=message,
                media_url=media_url,
                declared_media_type=media_type,
                storage=media_storage,
            )
        return message

    @staticmethod
    async def add_promotional_message(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        conversation_id: uuid.UUID,
        sender_type: str = "system",
        body: str | None = None,
        media_url: str | None = None,
        media_type: str | None = None,
        sender_user_id: uuid.UUID | None = None,
        payload: dict | None = None,
        content_type: str = "text",
        template_name: str | None = None,
        template_vars: dict | None = None,
    ) -> Message:
        """Send a PROMOTIONAL message — the one §32 consent-checked door.

        `purpose` is deliberately NOT a parameter: the purpose of this method is
        marketing, so there is no flag for a caller to omit and no way to reach
        the send without the consent gate. A campaign, journey or broadcast that
        wants to reach customers uses this method; a transactional reply uses
        `add_message`.

        The gate runs BEFORE anything is written, so an opted-out customer is
        never left with a queued or half-sent message.
        """
        conversation = await ConversationService.get(session, tenant_id, conversation_id)
        consent = await evaluate_outbound_consent(
            session,
            tenant_id,
            customer_id=conversation.customer_id,
            channel=conversation.channel,
            purpose=MARKETING_PURPOSE,
        )
        if not consent.allowed:
            raise OutboundBlockedError(
                consent.reason,
                details={
                    "conversation_id": str(conversation_id),
                    "customer_id": str(conversation.customer_id),
                    "channel": consent.channel,
                    "purpose": consent.purpose,
                },
            )
        # §30-31 channel policy, §173 guardrail and the durable insert all still
        # apply — this door only adds the §32 check in front of them.
        return await ConversationService.add_message(
            session,
            tenant_id,
            conversation_id=conversation_id,
            direction="outbound",
            sender_type=sender_type,
            body=body,
            media_url=media_url,
            media_type=media_type,
            sender_user_id=sender_user_id,
            payload=payload,
            content_type=content_type,
            template_name=template_name,
            template_vars=template_vars,
        )

    @staticmethod
    async def send_outbound_from_automation(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        customer_id: uuid.UUID,
        body: str | None = None,
        template_name: str | None = None,
        template_vars: dict | None = None,
        channel: str = "whatsapp",
        source: str = "automation",
        correlation_id: str | None = None,
        media_url: str | None = None,
        media_type: str | None = None,
        content_type: str = "text",
    ) -> Message:
        """§30 — the ONE door automation actors (campaign/journey/workflow)
        send through.

        Resolves or opens the customer's conversation on the configured
        channel, then goes through ``add_promotional_message`` so the §32
        marketing-consent gate, the §30 channel/window policy, the §173
        guardrail chain and the durable queued outbound ALL apply — an
        automation never gets a side door around the rules a human sender
        follows.
        """
        conversation = await ConversationService.get_or_create(
            session, tenant_id, customer_id=customer_id, channel=channel
        )
        payload: dict = {"source": source}
        if correlation_id:
            payload["correlation_id"] = correlation_id
        return await ConversationService.add_promotional_message(
            session,
            tenant_id,
            conversation_id=conversation.id,
            body=body,
            media_url=media_url,
            media_type=media_type,
            content_type=content_type,
            template_name=template_name,
            template_vars=template_vars,
            payload=payload,
        )

    @staticmethod
    async def set_status(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        conversation_id: uuid.UUID,
        status: str,
    ) -> Conversation:
        """Move a conversation through the §156 lifecycle states.

        open | waiting_customer | waiting_human | waiting_ai | paused | closed
        Legacy "pending" is accepted and normalized to "open"; anything else
        outside the lifecycle is rejected.
        """
        normalized = normalize_conversation_status(status)
        if normalized not in CONVERSATION_STATUSES:
            raise ValidationError(
                f"status must be one of {sorted(CONVERSATION_STATUSES)}, got {status!r}"
            )
        conversation = await ConversationService.get(session, tenant_id, conversation_id)
        conversation.status = normalized
        await session.flush()
        return conversation

    @staticmethod
    async def assign(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        conversation_id: uuid.UUID,
        *,
        assigned_to_user_id: uuid.UUID | None,
        assigned_by_user_id: uuid.UUID,
    ) -> Assignment:
        conversation = await ConversationService.get(session, tenant_id, conversation_id)
        conversation.assignee_user_id = assigned_to_user_id
        assignment = Assignment(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            assigned_to_user_id=assigned_to_user_id,
            assigned_by_user_id=assigned_by_user_id,
        )
        session.add(assignment)
        await session.flush()
        return assignment

    @staticmethod
    async def close(
        session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> Conversation:
        conversation = await ConversationService.get(session, tenant_id, conversation_id)
        conversation.status = "closed"
        conversation.unread_count = 0
        return conversation

    # ------------------------------------------------------------------
    # §137: the inbox LIST is not here. It lives in ``conversations/inbox.py``
    # (``InboxQuery``), which answers Conversation + Customer + Last Message +
    # Assignment in one statement. It used to be two methods on this class —
    # ``list_inbox``, which imported ``CustomerService`` and bolted
    # ``customer_name`` onto ORM instances, and ``inbox_query``, which selected
    # three columns that no migration ever created. A write service that owns a
    # read is a read nobody can price and nobody tests.
    # ------------------------------------------------------------------

    @staticmethod
    async def quoted_targets(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        conversation_id: uuid.UUID,
        message_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, Message]:
        """Messages a page of replies quotes, even when older than the page.

        Scoped to the conversation (not just the tenant) so a forged reference
        can never surface another customer's text.
        """
        if not message_ids:
            return {}
        found = await session.execute(
            select(Message).where(
                Message.tenant_id == tenant_id,
                Message.conversation_id == conversation_id,
                Message.id.in_(message_ids),
            )
        )
        return {m.id: m for m in found.scalars()}

    @staticmethod
    async def list_messages(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        conversation_id: uuid.UUID,
        *,
        limit: int = 100,
        before_created_at=None,
        before_id: uuid.UUID | None = None,
        after_created_at=None,
        after_id: uuid.UUID | None = None,
    ) -> list[Message]:
        """Newest-first keyset fetch, returned oldest-first for display.

        Pass before_created_at (with before_id for stable ties) to page
        backwards through the history.
        Pass after_created_at (with after_id for stable ties) to page
        forwards / poll for newer messages.
        """
        await ConversationService.get(session, tenant_id, conversation_id)
        stmt = select(Message).where(
            Message.tenant_id == tenant_id,
            Message.conversation_id == conversation_id,
            Message.deleted_at.is_(None),
        )
        if after_created_at is not None and after_id is not None:
            stmt = stmt.where(
                tuple_(Message.created_at, Message.id) > tuple_(after_created_at, after_id)
            )
        elif after_created_at is not None:
            stmt = stmt.where(Message.created_at > after_created_at)
        elif before_created_at is not None and before_id is not None:
            stmt = stmt.where(
                tuple_(Message.created_at, Message.id) < tuple_(before_created_at, before_id)
            )
        elif before_created_at is not None:
            stmt = stmt.where(Message.created_at < before_created_at)

        if after_created_at is not None:
            stmt = stmt.order_by(Message.created_at.asc(), Message.id.asc()).limit(limit)
            return list((await session.execute(stmt)).scalars().all())
        else:
            stmt = stmt.order_by(Message.created_at.desc(), Message.id.desc()).limit(limit)
            return list((await session.execute(stmt)).scalars().all())[::-1]

    @staticmethod
    async def audio_transcripts(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        message_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, tuple[str | None, str | None]]:
        """§35: (transcription_status, transcript_text) per audio-bearing message.

        The AI context builder needs voice transcripts and this is the only
        module allowed to read the attachment table; returning raw columns keeps
        the prompt-shaping decision on the AI side.
        """
        if not message_ids:
            return {}
        rows = (
            await session.execute(
                select(
                    Attachment.message_id,
                    Attachment.transcription_status,
                    Attachment.transcript_text,
                ).where(
                    Attachment.tenant_id == tenant_id,
                    Attachment.message_id.in_(message_ids),
                    Attachment.mime_type.like("audio/%"),
                )
            )
        ).all()
        return {message_id: (status, text) for message_id, status, text in rows}

    @staticmethod
    async def attachment_storage_keys(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        message_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, str]:
        """Return tenant-scoped durable media keys for a page of messages."""
        if not message_ids:
            return {}
        rows = (
            await session.execute(
                select(Attachment.message_id, Attachment.storage_key).where(
                    Attachment.tenant_id == tenant_id,
                    Attachment.message_id.in_(message_ids),
                    Attachment.storage_key.is_not(None),
                )
            )
        ).all()
        return {message_id: key for message_id, key in rows if message_id and key}

    # Largest mute WhatsApp offers is "always"; we store it as a far-future date.
    MUTE_ALWAYS = datetime(9999, 12, 31, tzinfo=UTC)
    # WhatsApp allows three pinned chats; the store shares one pinned strip.
    MAX_PINNED = 3

    @staticmethod
    async def set_list_state(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        conversation_id: uuid.UUID,
        *,
        pinned: bool | None = None,
        muted_until: datetime | None | str = "keep",
        archived: bool | None = None,
        marked_unread: bool | None = None,
    ) -> Conversation:
        """Move a conversation's shared list flags. Only the named flags change.

        Pinned and archived are exclusive, as in WhatsApp: archiving unpins, and
        pinning an archived chat brings it back. Never touches the provider.
        """
        conversation = await ConversationService.get(session, tenant_id, conversation_id)
        now = datetime.now(UTC)
        if archived is True:
            conversation.archived_at = now
            conversation.pinned_at = None
        elif archived is False:
            conversation.archived_at = None
        if pinned is True:
            if conversation.pinned_at is None:
                held = (
                    await session.execute(
                        select(func.count())
                        .select_from(Conversation)
                        .where(
                            Conversation.tenant_id == tenant_id,
                            Conversation.pinned_at.is_not(None),
                            Conversation.id != conversation_id,
                        )
                    )
                ).scalar_one()
                if held >= ConversationService.MAX_PINNED:
                    raise ConflictError(
                        f"at most {ConversationService.MAX_PINNED} conversations can be pinned"
                    )
            conversation.pinned_at = conversation.pinned_at or now
            conversation.archived_at = None
        elif pinned is False:
            conversation.pinned_at = None
        if muted_until != "keep":
            conversation.muted_until = muted_until
        if marked_unread is not None:
            conversation.marked_unread = marked_unread
        await session.flush()
        return conversation

    @staticmethod
    async def mark_read(
        session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> Conversation:
        conversation = await ConversationService.get(session, tenant_id, conversation_id)
        # ``conversations.unread_count`` is the ONE read-flag this system has:
        # inbound appends increment it in the same transaction and this call (and
        # ``close``) zeroes it. Messages carry no per-row read marker —
        # ``messages.status`` is the OUTBOUND delivery lifecycle
        # (received|queued|sending|sent|delivered|read, models.py:172) and
        # ``gateway/ingest.py:302`` drives "read" from provider receipts, so
        # rewriting inbound rows here would corrupt that state machine. The
        # ``select(Message)`` this used to run returned rows into the void: one
        # round trip per mark-read, no effect. InboxQuery reads this column live,
        # so the badge is correct the moment this transaction commits. Flush the
        # zero before returning: InboxQuery uses a textual SELECT, which does not
        # trigger SQLAlchemy's ORM autoflush and would otherwise observe the old
        # database value if the same request reads the inbox again.
        conversation.unread_count = 0
        conversation.marked_unread = False
        await session.flush()
        return conversation

    @staticmethod
    async def audit(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        actor_user_id: uuid.UUID | None,
        action: str,
        resource_id: str,
    ) -> None:
        from app.core.audit import write_audit_row

        await write_audit_row(
            session,
            tenant_id,
            actor_user_id,
            action=action,
            resource_type="conversation",
            resource_id=resource_id,
        )

    @staticmethod
    async def reconcile_unknown_messages(
        session: AsyncSession,
        tenant_id: uuid.UUID | None = None,
        *,
        stuck_threshold_minutes: int = 15,
    ) -> list[dict]:
        """Reconcile messages stuck in 'unknown' or 'sending'.

        - If message was sending or unknown for longer than stuck_threshold_minutes,
          and no provider receipt arrived, transition to 'failed' with definitive error.
        - Emits an in-app notification / audit trail so agents know an
          outbound message failed delivery.
        """
        from datetime import timedelta

        cutoff = datetime.now(UTC) - timedelta(minutes=stuck_threshold_minutes)
        stmt = select(Message).where(
            Message.status.in_(["unknown", "sending"]),
            Message.created_at <= cutoff,
        )
        if tenant_id is not None:
            stmt = stmt.where(Message.tenant_id == tenant_id)

        stuck_messages = list((await session.execute(stmt)).scalars().all())
        results = []
        for msg in stuck_messages:
            old_status = msg.status
            msg.status = "failed"
            msg.error = (
                f"Reconciled from '{old_status}' after "
                f"{stuck_threshold_minutes}m: provider unacknowledged"
            )
            results.append(
                {
                    "message_id": str(msg.id),
                    "tenant_id": str(msg.tenant_id),
                    "conversation_id": str(msg.conversation_id),
                    "old_status": old_status,
                    "new_status": "failed",
                }
            )
        if results:
            await session.flush()
        return results
