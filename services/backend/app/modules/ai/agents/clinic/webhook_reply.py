"""Clinic-agent fan-out for inbound WhatsApp messages.

Ports the dashboard webhook's behaviour (``apps/dashboard/src/routes/api/
whatsapp/webhook.js``) onto the backend's ingest path — WITHOUT breaking
the §22 design: the webhook request path still only verifies, dedupes
and queues (``webhooks.py: _ingest_one``). This module is called from
``IngestService.process_webhook_event`` — the *worker-side* block that
runs after the queue, where the slow work belongs.

Dashboard behaviour ported, per inbound message (``content_type`` is the
canonical §155 value from the WhatsApp adapter's ``extract_content``):

* text / interactive reply (``body`` set, content ``text``/``buttons``/
  ``list``) → run one clinic-agent turn; persist the reply as an
  outbound ``ai`` message (guardrail-checked by ``add_message``).
  No LLM configured → no reply, no crash (the turn reports
  ``model_not_configured``; the message is already stored).
* voice note (content ``voice``) → human handover only (dashboard P0-7):
  the agent never answers audio in v1; the thread moves to
  ``waiting_human`` with reason ``voice_or_media``.
* media / location / contact / reaction with no text → stored only
  (ingest already wrote the row); the agent is not run and the thread
  is not handed over — staff see it in the inbox and answer.
* thread already ``waiting_human`` (bot paused) → the agent is not run.

Anything in here that raises is swallowed by the caller: an agent
failure must never fail ingest or lose the stored inbound message.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.models import Clinic
from app.modules.conversations.gateway.base import InboundMessage
from app.modules.conversations.service import ConversationService

logger = logging.getLogger(__name__)

#: Canonical content types that carry answerable text.
_TEXTUAL_CONTENT = frozenset({"text", "buttons", "list"})


async def maybe_run_clinic_agent(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    message: InboundMessage,
    conversation_id: uuid.UUID,
) -> str:
    """Run the clinic agent for one stored inbound message.

    Returns a dashboard-webhook-style tag: ``replied`` | ``handoff`` |
    ``handoff_voice`` | ``stored_media`` | ``paused`` | ``skipped``
    (no clinic / no LLM / non-WhatsApp / no answerable text).
    Never raises.
    """
    try:
        return await _run(session, tenant_id=tenant_id, channel=channel,
                          message=message, conversation_id=conversation_id)
    except Exception:  # noqa: BLE001 — agent failure must not fail ingest
        logger.exception("clinic agent fan-out failed tenant=%s", tenant_id)
        return "skipped"


async def _run(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    message: InboundMessage,
    conversation_id: uuid.UUID,
) -> str:
    from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
    from app.modules.ai.handover import request_human_takeover

    if channel != "whatsapp":
        return "skipped"
    clinic = (
        await session.execute(select(Clinic).where(Clinic.tenant_id == tenant_id))
    ).scalar_one_or_none()
    if clinic is None:
        return "skipped"
    conversation = await ConversationService.get(
        session, tenant_id, conversation_id
    )
    if conversation.status == "waiting_human":
        return "paused"
    if message.content_type == "voice":
        await request_human_takeover(
            session, tenant_id, conversation_id=conversation.id,
            reason="voice_or_media",
            note="voice note — agent does not answer audio in v1",
        )
        await ConversationService.set_status(
            session, tenant_id, conversation.id, "waiting_human")
        return "handoff_voice"
    if message.content_type not in _TEXTUAL_CONTENT or not (message.body or "").strip():
        # Media / location / contact / reaction without text: stored by
        # ingest already; staff answer from the inbox.
        return "stored_media"
    phone = str(message.customer_ref or "")
    agent_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"clinic-agent:{tenant_id}")
    # Daily bot-message cap (audit review-2 item 7c): the stored
    # ``max_bot_msgs_per_conversation_per_day`` is ENFORCED — at the cap
    # the bot sends nothing and hands the thread to a human, before the
    # turn spends a model call on a reply that could not be sent.
    from app.modules.ai.agents.clinic.limits import bot_cap_state

    cap = await bot_cap_state(session, clinic, conversation.id)
    if cap["reached"]:
        await request_human_takeover(
            session, tenant_id, conversation_id=conversation.id,
            reason="bot_message_cap_reached",
            note=(
                "bot message cap reached: "
                f"{cap['sent_today']} of {cap['cap']} bot messages today"
            ),
        )
        await ConversationService.set_status(
            session, tenant_id, conversation.id, "waiting_human")
        return "handoff"
    # The stored inbound row's id, so history excludes the message this
    # turn is answering (ingest stored it before fanning out).
    inbound_id = None
    if message.channel_message_id:
        from app.modules.conversations.models import Message

        stored = (
            await session.execute(
                select(Message).where(
                    Message.tenant_id == tenant_id,
                    Message.conversation_id == conversation.id,
                    Message.channel_message_id == message.channel_message_id,
                )
            )
        ).scalar_one_or_none()
        if stored is not None:
            inbound_id = stored.id
    outcome = await run_clinic_turn(
        session,
        TurnInput(
            tenant_id=tenant_id, conversation_id=conversation.id,
            agent_id=agent_id, patient_phone=phone,
            patient_name=message.customer_name,
            inbound_message_id=inbound_id,
            body=message.body, content_type=message.content_type,
            channel=channel, clinic_timezone=clinic.timezone,
        ),
    )
    if outcome.blocked_reason == "model_not_configured":
        return "skipped"
    if outcome.handover_reason is not None:
        reason = outcome.handover_reason
        if reason == "policy":
            reason = "complex_problem"
        await request_human_takeover(
            session, tenant_id, conversation_id=conversation.id,
            reason=reason, note=outcome.handover_note,
            packet=outcome.handover_packet,
        )
        await ConversationService.set_status(
            session, tenant_id, conversation.id, "waiting_human")
        return "handoff"
    if outcome.reply:
        await ConversationService.add_message(
            session, tenant_id, conversation_id=conversation.id,
            direction="outbound", sender_type="ai", body=outcome.reply,
        )
    if outcome.tokens_in or outcome.tokens_out:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from app.modules.ai.agents.clinic.models import LlmUsage

        try:
            tz = ZoneInfo(clinic.timezone or "Asia/Riyadh")
        except Exception:
            tz = ZoneInfo("Asia/Riyadh")
        session.add(LlmUsage(
            tenant_id=tenant_id, clinic_id=clinic.id,
            date=datetime.now(tz).date().isoformat(), purpose="whatsapp",
            model="automatic", tokens_in=outcome.tokens_in,
            tokens_out=outcome.tokens_out,
            cost_usd=round((outcome.tokens_in + outcome.tokens_out) * 0.0000006, 6),
        ))
    return "replied"
