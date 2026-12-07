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
* voice note (content ``voice``) → the turn runs so the patient gets
  the fixed voice_note receipt (kind ``voice_note``: the team will
  listen and follow up); the thread still moves to ``waiting_human``
  with reason ``voice_or_media``. No LLM configured → the fixed
  receipt still goes out (it needs no model call), but the handover
  still happens.
* Messenger / Instagram / Telegram ride the same ``TurnInput`` as
  WhatsApp (P1-5 fan-out); channel is passed through so job enqueueing
  stays WhatsApp-only.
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
    ``handoff_voice`` | ``stored_media`` | ``paused`` | ``shadow`` |
    ``skipped`` (no clinic / no LLM / unsupported channel /
    no answerable text). Never raises.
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

    # P1-5 fan-out: WhatsApp, Messenger, Instagram and Telegram all
    # ride the same TurnInput; anything else is not an agent channel.
    if channel not in ("whatsapp", "messenger", "instagram", "telegram"):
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
        # P1-1: the turn's voice branch returns the fixed voice_note
        # receipt (team will listen and follow up); the thread still
        # hands over — the agent never answers audio in v1. The
        # receipt send is best-effort: outside the 24h window a
        # free-form reply is policy-blocked (an approved template
        # would be required), so the handover still stands and staff
        # follow up.
        _voice_outcome = await _run_turn(
            session, tenant_id=tenant_id, channel=channel,
            message=message, conversation_id=conversation.id,
            clinic=clinic,
        )
        if _voice_outcome is not None and _voice_outcome.reply:
            try:
                await ConversationService.add_message(
                    session, tenant_id, conversation_id=conversation.id,
                    direction="outbound", sender_type="ai", body=_voice_outcome.reply,
                )
            except Exception:  # noqa: BLE001 — a blocked ack send must not fail the handover
                logger.warning(
                    "clinic.voice_ack_not_sent conversation_id=%s",
                    conversation.id,
                )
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
    outcome = await _run_turn(
        session, tenant_id=tenant_id, channel=channel,
        message=message, conversation_id=conversation.id, clinic=clinic,
    )
    if outcome is None:
        return "skipped"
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
        # P1-1: a verified handover ack DOES reach the patient.
        if outcome.reply:
            await ConversationService.add_message(
                session, tenant_id, conversation_id=conversation.id,
                direction="outbound", sender_type="ai", body=outcome.reply,
            )
        return "handoff"
    # P2-7 shadow mode: the draft is scored, not sent — a human sends.
    if outcome.shadow:
        return "shadow"
    if outcome.reply:
        await ConversationService.add_message(
            session, tenant_id, conversation_id=conversation.id,
            direction="outbound", sender_type="ai", body=outcome.reply,
        )
    if outcome.tokens_in or outcome.tokens_out:
        await _record_usage(session, tenant_id, clinic, outcome)
    return "replied"


def _button_payload_from_raw(message: InboundMessage) -> dict | None:
    """Button payload from the provider raw message (P1-5).

    WhatsApp ``interactive.button_reply.id`` is ``confirm:<draft_id>``
    / ``change:<draft_id>`` (see ``booking_flow.confirmation_buttons``);
    the title is display-only and is never parsed. Messenger quick
    replies carry the payload in ``quick_reply.payload``.
    """
    raw = message.raw if isinstance(message.raw, dict) else {}
    interactive = raw.get("interactive") or {}
    button_reply = interactive.get("button_reply") or {}
    button_id = str(button_reply.get("id") or "")
    if button_id.startswith(("confirm:", "change:")):
        action, _, draft_id = button_id.partition(":")
        return {"type": action, "draft_id": draft_id}
    quick = raw.get("quick_reply") or {}
    payload = quick.get("payload")
    if isinstance(payload, str):
        import json as _json

        try:
            parsed = _json.loads(payload)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("type") in ("confirm", "change"):
            return parsed
    return None


async def _run_turn(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    message: InboundMessage,
    conversation_id: uuid.UUID,
    clinic: Clinic,
):
    """One clinic-agent turn.

    Returns the ``TurnOutcome`` (None when the turn itself could not
    run). No interim message is sent while the turn runs — the patient
    simply waits for the real reply.
    """
    from app.modules.ai.agents.clinic.turn import (
        TurnInput,
        earliest_unanswered_inbound,
        run_clinic_turn,
    )

    phone = str(message.customer_ref or "")
    agent_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"clinic-agent:{tenant_id}")
    conversation = await ConversationService.get(
        session, tenant_id, conversation_id
    )
    # The stored inbound row's id, so history excludes the message this
    # turn is answering (ingest stored it before fanning out).
    inbound_id = None
    inbound_created_at = None
    earliest_unanswered_created_at = None
    earliest_unanswered_message_id = None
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
            # The latency breakdown's t0: when the inbound ARRIVED (the
            # webhook's stored timestamp), so the trace can report the
            # end-to-end reply latency and the queue/drain wait.
            inbound_created_at = stored.created_at
            # Backlog honesty (live bug 2026-12-07): when messages
            # queued while the thread was blocked, the turn is
            # triggered by the LATEST message — measuring from it hides
            # the wait the earliest unanswered message already spent.
            # The latency t0 is the earliest inbound with no AI reply
            # after it (the triggering message itself qualifies, so
            # with no backlog this is just the triggering message).
            _earliest = await earliest_unanswered_inbound(
                session, tenant_id, conversation.id
            )
            if _earliest is not None:
                earliest_unanswered_created_at, earliest_unanswered_message_id = (
                    _earliest
                )
    return await run_clinic_turn(
        session,
        TurnInput(
            tenant_id=tenant_id, conversation_id=conversation.id,
            agent_id=agent_id, patient_phone=phone,
            patient_name=message.customer_name,
            inbound_message_id=inbound_id,
            inbound_created_at=inbound_created_at,
            earliest_unanswered_created_at=earliest_unanswered_created_at,
            earliest_unanswered_message_id=earliest_unanswered_message_id,
            body=message.body, content_type=message.content_type,
            channel=channel, clinic_timezone=clinic.timezone,
            structured_payload=_button_payload_from_raw(message),
        ),
    )


async def _record_usage(session, tenant_id, clinic, outcome) -> None:
    """Record LLM usage with the REAL model rate (P2-3 / G10 fix).

    The old flat 6e-7 $/token was wrong by ~20× for Sonnet (3.0/15.0
    per 1M) and ~4× for Qwen — any token cap built on it was
    decorative.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.modules.ai.agents.clinic.costing import cost_usd
    from app.modules.ai.agents.clinic.models import LlmUsage

    try:
        tz = ZoneInfo(clinic.timezone or "Asia/Riyadh")
    except Exception:
        tz = ZoneInfo("Asia/Riyadh")
    model = (outcome.timings or {}).get("model")
    session.add(LlmUsage(
        tenant_id=tenant_id, clinic_id=clinic.id,
        date=datetime.now(tz).date().isoformat(), purpose="whatsapp",
        model=model or "unknown", tokens_in=outcome.tokens_in,
        tokens_out=outcome.tokens_out,
        cost_usd=cost_usd(model, outcome.tokens_in, outcome.tokens_out),
    ))
