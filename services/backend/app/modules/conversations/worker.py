"""WhatsApp delivery worker — the drain for the two queues that had no consumer.

Two gaps, one worker, both driven by the same cron call
(``POST /api/jobs/run`` — see ``app/routers/dashboard.py``):

1. **Outbound** — ``messages`` rows with ``direction='outbound'``,
   ``channel='whatsapp'``, ``status='queued'``. They are written by
   ``ConversationService.add_message`` (staff replies, the clinic-agent
   fan-out, job reminders) and by nothing else; until this worker ran,
   nothing ever delivered them. The worker claims each row, re-checks
   the 24-hour window policy at send time, and delivers it through the
   WhatsApp Cloud API adapter. Delivery receipts (``sent → delivered →
   read``) arrive on the webhook and are applied by the already-existing
   ``IngestService.apply_status_updates`` — this worker does not own
   that path, it only produces rows the receipts can advance.
2. **Inbound** — ``webhook_events`` rows with
   ``processing_status='pending'`` (``webhook.ingest``). The webhook
   request path ends at queueing them (``webhooks.py: _ingest_one``,
   §22); ``IngestService.process_webhook_event`` — parse, store, agent
   fan-out, status updates — is the worker-side block. This drain runs
   it, so one cron call carries a message all the way from Meta's
   delivery to the agent's queued reply to the customer's phone.

Safety rules, all deliberate:

* **A message is never sent twice.** The claim is ONE atomic UPDATE
  (``status IN ('queued','sending') AND next_attempt_at IS NULL OR <=
  now`` → ``'sending'`` with a claim deadline); the row is claimed only
  when the UPDATE reports one row changed, and the send happens only
  after the claim. Two workers racing the same row: exactly one wins.
* **Retries cover message sends only.** A failed send is re-queued
  with backoff (60s → 5m → 15m → 1h → 4h, max 5 attempts, then
  ``failed``). No booking, appointment or job write is ever retried
  here — those already happened before the message was queued, and
  this worker never touches them.
* **The window is re-checked at send time.** A reply queued inside
  the 24h window may outlive it; the worker re-runs
  ``MessagingPolicyService`` and, outside the window without an
  approved template, marks the row ``failed`` with the reason instead
  of sending it into Meta's 131047 rejection. Free-form inside the
  window, approved Utility template only outside it — the same rules
  ``add_message`` enforced at queue time, not new ones.
* **No credentials, no send, no failure.** A tenant without WhatsApp
  credentials (no Integration row, no env fallback) keeps its rows
  ``queued`` and is reported as ``no_credentials``. A missing key must
  never burn retries or mark a customer's reply failed. The number
  the settings screen saved on the clinic is the send number
  (``whatsapp_connection_status``); if it disagrees with the number
  the connected credentials carry, the channel is a mismatch and
  nothing is sent until the numbers agree — never silently from a
  number the dashboard does not show.
* **One message failing never stops the batch**, and a drain failure
  never fails the ``/api/jobs/run`` response that triggered it.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import bind_tenant
from app.core.errors import ExternalProviderError
from app.modules.conversations.gateway.base import OutboundMessage, ProviderCredentials
from app.modules.conversations.gateway.whatsapp import whatsapp_adapter
from app.modules.conversations.models import Conversation, Message
from app.modules.customers.models import Customer, CustomerIdentity
# Side-effect import: registers the `tenants` and `users` tables on
# Base.metadata. Every TenantMixin model FKs to tenants.id and several
# conversation models (Conversation, Message, Assignment) FK to users.id;
# the worker process never imports app/main.py — the only place that
# registered all models — so without this the first flush in a drain
# raises NoReferencedTableError ("could not find table 'tenants'") and
# poisons the session (live bug 2026-12-06: worker-loop crashed every
# cycle). Importing the module registers both tables; the names are
# unused here.
from app.modules.identity.models import Tenant, User  # noqa: F401
from app.modules.platform.models import WebhookEvent

logger = logging.getLogger(__name__)

#: A claim (status='sending') older than this belongs to a worker that
#: died mid-send and may be reclaimed. The reclaim can, in the worst
#: case, resend a message whose first send reached Meta but whose
#: commit never landed — a window of one UPDATE, and the alternative
#: (a row stuck 'sending' forever) loses the reply for certain.
CLAIM_TIMEOUT_SECONDS = 600
#: Backoff between send attempts: 60s → 5m → 15m → 1h → 4h. Indexed by
#: (attempts - 1); the last value repeats past the end.
RETRY_DELAYS_SECONDS: tuple[int, ...] = (60, 300, 900, 3600, 14400)
#: Stale 'sending' rows are reclaimed, but a row is never retried
#: forever: after this many attempts it is 'failed' for staff to see.
MAX_SEND_ATTEMPTS_FALLBACK = 5

#: Statuses the worker may claim. 'unknown' is deliberately NOT here:
#: a send whose result was lost is reconciled by provider receipts
#: (or the manual reconcile endpoint), never re-sent blindly.
_CLAIMABLE_STATUSES = ("queued", "sending")

_STATUS_CODE_RE = re.compile(r"\b(\d{3})\b")


def classify_send_error(exc: Exception) -> str:
    """'retryable' | 'permanent' | 'unknown_result' for a send failure.

    * Transport failures (timeout, connection) and Meta 5xx / 429 are
      transient — the message was not accepted, try again with backoff.
    * Meta 4xx is permanent: the request itself is wrong (bad number,
      closed window, unapproved template, bad token). Retrying the same
      request cannot succeed; the row is failed with Meta's text.
    * A 2xx with no message id in the body is 'unknown_result': the
      send may or may not have happened, so it is NOT retried — the row
      goes to status 'unknown', which the webhook receipts (or the
      manual reconcile) advance when Meta reports what happened.
    """
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return "retryable"
    text = str(exc)
    if "no message id in response" in text or "empty message id in response" in text:
        return "unknown_result"
    match = _STATUS_CODE_RE.search(text)
    if match:
        code = int(match.group(1))
        if code == 429 or code >= 500:
            return "retryable"
        if 400 <= code < 500:
            return "permanent"
    # No status to read (breaker open, unexpected shape): assume the
    # provider is having a bad moment, not that the request is wrong.
    return "retryable"


def _as_utc(moment: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; the assembly always writes UTC."""
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _retry_delay_seconds(attempts: int) -> int:
    index = min(max(attempts - 1, 0), len(RETRY_DELAYS_SECONDS) - 1)
    return RETRY_DELAYS_SECONDS[index]


async def whatsapp_connection_status(
    session: AsyncSession, tenant_id: uuid.UUID
) -> dict:
    """One unified answer to "is WhatsApp connected for this tenant?".

    The number the settings screen saves (``clinic.whatsapp_phone_number_id``)
    is the source of truth for the SEND number: the worker sends from
    that number when it is set, and falls back to the number carried by
    the connected Integration row / env vars only when the screen has
    none saved (legacy setups that connected before the screen existed).
    The access token always comes from the Integration credentials or
    the env vars — it is never stored on the clinic and never returned
    by any endpoint.

    ``connected`` is true only when a number AND a token are present
    AND they agree: if the screen saves one number while the
    Integration / env credentials carry a different one, the channel
    is ``number_mismatch`` — the worker must not silently send from a
    number the dashboard does not show, so it sends nothing until the
    numbers agree. ``reason`` is one of ``connected`` / ``no_number`` /
    ``no_token`` / ``number_mismatch``; no value here is a secret
    (phone-number ids are routing data, already returned by
    ``clinic_public``).
    """
    from app.modules.ai.agents.clinic.models import Clinic
    from app.modules.platform.services.channel_access import channel_credentials_config

    clinic = (
        await session.execute(
            select(Clinic)
            .where(Clinic.tenant_id == tenant_id)
            .order_by(Clinic.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    saved_number = (clinic.whatsapp_phone_number_id or "").strip() if clinic else ""
    display_name = (clinic.whatsapp_display or "").strip() if clinic else ""

    config = await channel_credentials_config(session, tenant_id, "whatsapp")
    integration_number = str(config.get("phone_number_id") or "").strip() if config else ""
    integration_token = str(config.get("access_token") or "").strip() if config else ""
    settings = get_settings()
    env_number = (settings.whatsapp_phone_number_id or "").strip()
    env_token = (settings.whatsapp_access_token or "").strip()

    credential_number = integration_number or env_number
    if integration_token:
        token_source = "integration"
        token = integration_token
    elif env_token:
        token_source = "env"
        token = env_token
    else:
        token_source = None
        token = ""

    if saved_number:
        effective_number = saved_number
        number_source = "clinic"
    elif credential_number:
        effective_number = credential_number
        number_source = "integration" if integration_number else "env"
    else:
        effective_number = ""
        number_source = None

    mismatch = bool(saved_number and credential_number and saved_number != credential_number)
    if mismatch:
        reason = "number_mismatch"
    elif not effective_number:
        reason = "no_number"
    elif not token:
        reason = "no_token"
    else:
        reason = "connected"
    return {
        "connected": reason == "connected",
        "reason": reason,
        "phone_number_id": effective_number or None,
        "saved_phone_number_id": saved_number or None,
        "credential_phone_number_id": credential_number or None,
        "token_source": token_source,
        "number_source": number_source,
        "display_name": display_name or None,
    }


async def resolve_whatsapp_credentials(
    session: AsyncSession, tenant_id: uuid.UUID
) -> ProviderCredentials | None:
    """The WhatsApp credentials for one tenant, or None.

    One unified source (see ``whatsapp_connection_status``): the
    number the settings screen saved on the clinic drives the send
    (Integration / env number only when the screen saved none), the
    token comes from the Integration row or the env vars, and a
    mismatch between the saved number and the credential number is
    NOT a credential — the worker sends nothing until they agree.
    Both halves of a source must be present; a token without a number
    (or vice versa) is not a credential.
    """
    status = await whatsapp_connection_status(session, tenant_id)
    if not status["connected"]:
        if status["reason"] == "number_mismatch":
            logger.warning(
                "worker.whatsapp_number_mismatch tenant=%s saved=%s credential=%s",
                tenant_id, status["saved_phone_number_id"],
                status["credential_phone_number_id"],
            )
        return None
    # The status answers the number question; the token itself is
    # re-read here (Integration first, env second) and never leaves
    # this function except inside the credentials object the adapter
    # sends with — the status dict carries no token value.
    from app.modules.platform.services.channel_access import channel_credentials_config

    config = await channel_credentials_config(session, tenant_id, "whatsapp")
    token = str((config or {}).get("access_token") or "").strip()
    if not token:
        token = (get_settings().whatsapp_access_token or "").strip()
    return ProviderCredentials(
        {
            "phone_number_id": status["phone_number_id"],
            "access_token": token,
        }
    )


async def _customer_ref(
    session: AsyncSession, tenant_id: uuid.UUID, conversation: Conversation
) -> str | None:
    """The WhatsApp handle to send to: the customer's whatsapp identity,
    else the stored phone number. None when the conversation has no
    reachable handle (the row is then failed, not sent to nobody)."""
    identity = (
        await session.execute(
            select(CustomerIdentity).where(
                CustomerIdentity.tenant_id == tenant_id,
                CustomerIdentity.customer_id == conversation.customer_id,
                CustomerIdentity.channel == "whatsapp",
            )
        )
    ).scalar_one_or_none()
    if identity is not None and (identity.external_id or "").strip():
        return identity.external_id
    customer = (
        await session.execute(
            select(Customer).where(
                Customer.tenant_id == tenant_id, Customer.id == conversation.customer_id
            )
        )
    ).scalar_one_or_none()
    if customer is not None and (customer.phone or "").strip():
        return customer.phone
    return None


async def _reply_to_provider_id(
    session: AsyncSession, tenant_id: uuid.UUID, message: Message
) -> str | None:
    """The provider id of the message this one replies to, if any."""
    if not message.reply_to_message_id:
        return None
    target = (
        await session.execute(
            select(Message.channel_message_id).where(
                Message.tenant_id == tenant_id, Message.id == message.reply_to_message_id
            )
        )
    ).scalar_one_or_none()
    return target or None


async def _build_outbound(
    session: AsyncSession, tenant_id: uuid.UUID, message: Message, customer_ref: str
) -> OutboundMessage:
    """A queued row as the adapter's OutboundMessage.

    Everything the adapter needs is already on the row (body, media,
    template name/vars, the human-agent flag recorded at queue time);
    nothing is composed here — the worker delivers, it never writes
    reply text.
    """
    meta: dict = dict(message.provider_metadata or {})
    reply_to = await _reply_to_provider_id(session, tenant_id, message)
    if reply_to:
        meta["reply_to_provider_id"] = reply_to
    if message.media_type:
        meta.setdefault("media_type", message.media_type)
    interactive = (message.provider_metadata or {}).get("interactive")
    if interactive:
        meta["interactive"] = interactive
    return OutboundMessage(
        tenant_id=tenant_id,
        conversation_id=message.conversation_id,
        message_id=message.id,
        customer_ref=customer_ref,
        body=message.body,
        media_url=message.media_url,
        template_name=message.template_name,
        template_vars=dict(message.template_vars or {}),
        meta=meta,
    )


async def _due_messages(
    session: AsyncSession, tenant_id: uuid.UUID, *, limit: int, now: datetime
) -> list[Message]:
    """Claimable outbound WhatsApp rows for one tenant, oldest first.

    Due = status 'queued' (never attempted, or re-queued after a
    retryable failure whose backoff has elapsed) or status 'sending'
    whose claim deadline has passed. The time filter is applied in
    Python: SQLite returns naive datetimes and the assembly writes UTC,
    so the comparison must normalise first (the same rule as the
    policy module). The candidate set is bounded by the status index.
    """
    rows = (
        await session.execute(
            select(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.channel == "whatsapp",
                Message.direction == "outbound",
                Message.status.in_(_CLAIMABLE_STATUSES),
            )
            .order_by(Message.created_at)
            .limit(limit * 2)
            # Fresh column state, not the identity map's: the claim and
            # settle steps below write through Core UPDATEs, so a
            # second drain on the same (long-lived) session must see
            # the attempts / next_attempt_at they wrote.
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    due: list[Message] = []
    for row in rows:
        nxt = _as_utc(row.next_attempt_at)
        if nxt is None or nxt <= now:
            due.append(row)
        if len(due) >= limit:
            break
    return due


async def _claim(
    session: AsyncSession, message_id: uuid.UUID, *, now: datetime
) -> bool:
    """Atomically claim one row for this worker.

    One UPDATE: 'queued' (or a stale 'sending' whose deadline passed)
    → 'sending' with a fresh claim deadline. Exactly one worker's
    UPDATE matches a row — the loser sees 0 rows changed and moves on.
    This is the whole duplicate-send defence.
    """
    deadline = now + timedelta(seconds=CLAIM_TIMEOUT_SECONDS)
    # Core (table) UPDATE, not an ORM bulk update: the ORM form
    # evaluates its WHERE in Python ("synchronize_session"), and a
    # naive datetime read back from SQLite cannot be compared with an
    # aware `now`. The SQL-side comparison is what the jobs runner
    # already relies on (run_at <= now).
    result = await session.execute(
        sa_update(Message.__table__)
        .where(
            Message.__table__.c.id == message_id,
            Message.__table__.c.status.in_(_CLAIMABLE_STATUSES),
            or_(
                Message.__table__.c.next_attempt_at.is_(None),
                Message.__table__.c.next_attempt_at <= now,
            ),
        )
        # Core UPDATE: the ORM onupdate on Message.updated_at never
        # fires here, so stamp it explicitly — the desktop delta sync
        # reads status changes off updated_at.
        .values(status="sending", next_attempt_at=deadline, updated_at=now)
    )
    return (result.rowcount or 0) == 1


async def _settle(
    session: AsyncSession, message_id: uuid.UUID, **values: object
) -> None:
    # Core UPDATE (see _claim): stamp updated_at explicitly so the
    # desktop delta sync sees the outcome.
    values.setdefault("updated_at", datetime.now(UTC))
    await session.execute(
        sa_update(Message.__table__)
        .where(Message.__table__.c.id == message_id)
        .values(**values)
    )


async def drain_outbound_whatsapp(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    limit: int | None = None,
    adapter=None,
    http_client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    max_attempts: int | None = None,
) -> dict:
    """Deliver one tenant's due queued WhatsApp messages.

    Returns a counts dict (``sent`` / ``failed`` / ``blocked_window`` /
    ``retried`` / ``unknown`` / ``skipped_no_credentials``). Never
    raises for a single message's failure; a caller-level failure
    (e.g. the DB is down) is the only thing that propagates. Each
    message commits on its own, so a crash mid-batch keeps every send
    already made.
    """
    from app.modules.conversations.policy import (
        MessagingPolicyService,
        template_language,
    )
    from app.modules.conversations.service import ConversationService

    settings = get_settings()
    now = now or datetime.now(UTC)
    limit = limit if limit is not None else settings.worker_drain_limit
    max_attempts = max_attempts if max_attempts is not None else settings.worker_max_attempts
    adapter = adapter or whatsapp_adapter
    result: dict = {
        "checked": 0,
        "sent": 0,
        "failed": 0,
        "blocked_window": 0,
        "retried": 0,
        "unknown": 0,
        "skipped_no_credentials": False,
        "errors": [],
    }
    await bind_tenant(session, tenant_id)

    due = await _due_messages(session, tenant_id, limit=limit, now=now)
    result["checked"] = len(due)
    if not due:
        return result

    credentials = await resolve_whatsapp_credentials(session, tenant_id)
    if credentials is None:
        # Nothing to send with. The rows stay queued — a missing key is
        # a configuration state, not a per-message failure. The reason
        # comes from the same unified status the settings screen shows
        # (no number / no token / saved number disagrees with the
        # connected credentials), so the worker never pretends a
        # disconnected channel is connected.
        status = await whatsapp_connection_status(session, tenant_id)
        result["skipped_no_credentials"] = True
        result["connection_reason"] = status["reason"]
        logger.info(
            "worker.no_credentials tenant=%s queued=%d reason=%s",
            tenant_id, len(due), status["reason"],
        )
        return result

    owned_client = http_client is None
    if owned_client:
        # trust_env=False: ambient proxy env vars (notably a no_proxy
        # with bracketed IPv6 entries) make a bare httpx.AsyncClient()
        # raise InvalidURL at construction in some environments; the
        # Graph endpoint is public and must never be proxied by them.
        http_client = httpx.AsyncClient(timeout=30, trust_env=False)
    try:
        for row in due:
            claimed = await _claim(session, row.id, now=now)
            if not claimed:
                # Another worker claimed it between the list and the
                # claim (or it stopped being due) — not an error.
                result["checked"] -= 1
                continue
            await session.commit()
            # The claim wrote through a Core UPDATE; refresh so the
            # attempts / status read below are the row's, not the
            # identity map's pre-claim snapshot.
            await session.refresh(row)
            message = row
            attempts = (message.send_attempts or 0) + 1
            try:
                conversation = await ConversationService.get(
                    session, tenant_id, message.conversation_id
                )
                # Window re-check at send time (see module docstring):
                # the queue-time check may be hours stale.
                decision = await MessagingPolicyService.evaluate_for_conversation(
                    session,
                    tenant_id,
                    conversation,
                    template_name=message.template_name,
                    language=template_language(message.template_vars),
                    sender_type=message.sender_type,
                    now=now,
                )
                if not decision.allowed:
                    await _settle(
                        session,
                        message.id,
                        status="failed",
                        send_attempts=attempts,
                        next_attempt_at=None,
                        error=f"window closed: {decision.reason}",
                    )
                    await session.commit()
                    result["blocked_window"] += 1
                    result["failed"] += 1
                    result["errors"].append(f"{message.id}: window closed: {decision.reason}")
                    continue
                customer_ref = await _customer_ref(session, tenant_id, conversation)
                if not customer_ref:
                    await _settle(
                        session,
                        message.id,
                        status="failed",
                        send_attempts=attempts,
                        next_attempt_at=None,
                        error="no WhatsApp handle for customer",
                    )
                    await session.commit()
                    result["failed"] += 1
                    result["errors"].append(f"{message.id}: no WhatsApp handle for customer")
                    continue
                outbound = await _build_outbound(session, tenant_id, message, customer_ref)
                provider_id = await adapter.send(credentials, outbound, _client=http_client)
            except Exception as exc:  # noqa: BLE001 — one message must not stop the batch
                kind = classify_send_error(exc)
                error_text = str(exc)[:500]
                if kind == "unknown_result":
                    # The send may have happened: do NOT retry. Status
                    # 'unknown' is what the webhook receipts reconcile.
                    await _settle(
                        session,
                        message.id,
                        status="unknown",
                        send_attempts=attempts,
                        next_attempt_at=None,
                        error=error_text,
                    )
                    await session.commit()
                    result["unknown"] += 1
                    result["errors"].append(f"{message.id}: send result unknown: {error_text}")
                    logger.warning(
                        "worker.send_unknown tenant=%s message=%s err=%s",
                        tenant_id, message.id, error_text,
                    )
                elif kind == "retryable" and attempts < max_attempts:
                    delay = _retry_delay_seconds(attempts)
                    await _settle(
                        session,
                        message.id,
                        status="queued",
                        send_attempts=attempts,
                        next_attempt_at=now + timedelta(seconds=delay),
                        error=error_text,
                    )
                    await session.commit()
                    result["retried"] += 1
                    result["errors"].append(f"{message.id}: retry in {delay}s: {error_text}")
                else:
                    await _settle(
                        session,
                        message.id,
                        status="failed",
                        send_attempts=attempts,
                        next_attempt_at=None,
                        error=error_text,
                    )
                    await session.commit()
                    result["failed"] += 1
                    result["errors"].append(f"{message.id}: {error_text}")
                continue
            await _settle_sent(session, message.id, provider_id, attempts)
            await session.commit()
            result["sent"] += 1
    finally:
        if owned_client and http_client is not None:
            await http_client.aclose()
    return result


async def _settle_sent(
    session: AsyncSession, message_id: uuid.UUID, provider_id: str, attempts: int
) -> None:
    """Mark a row sent with the provider's message id (no commit — the
    caller commits, as with every other settle).

    The provider id is unique per tenant (``uq_messages_tenant_
    channel_message_id``), and Meta never reuses one — but a
    duplicated id must not kill the batch or strand the row in
    'sending': the send WAS accepted, so the row is 'sent' with the
    collision noted in ``error`` and no provider id (receipts cannot
    be matched to it, and the manual reconcile owns that case).

    The first attempt runs inside a SAVEPOINT, not a session
    rollback: a rollback would expire every object the caller holds
    (and a later sync attribute access on one raises
    MissingGreenlet in async sessions). The savepoint rolls back
    only the failed UPDATE.
    """
    try:
        async with session.begin_nested():
            await _settle(
                session,
                message_id,
                status="sent",
                channel_message_id=provider_id,
                send_attempts=attempts,
                next_attempt_at=None,
                error=None,
            )
            await session.flush()
    except Exception:  # noqa: BLE001 — only the duplicate-id case is expected
        logger.warning(
            "worker.duplicate_provider_id message=%s provider_id=%s",
            message_id, provider_id,
        )
        await _settle(
            session,
            message_id,
            status="sent",
            channel_message_id=None,
            send_attempts=attempts,
            next_attempt_at=None,
            error=f"provider message id already recorded: {provider_id}",
        )


async def drain_webhook_events(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID | None = None,
    limit: int = 10,
    now: datetime | None = None,
) -> dict:
    """Run the worker-side block for pending WhatsApp webhook events.

    Each ``webhook_events`` row with ``processing_status`` in
    (``pending``, ``failed``) and attempts left is processed by
    ``IngestService.process_webhook_event`` — parse → store → agent
    fan-out → status updates — exactly the block the webhook request
    path queues and never runs (§22). A processed row also marks its
    ``webhook.ingest`` outbox event done. Failures are quarantined by
    ``mark_webhook_event_failed`` (``failed`` → ``dead`` after
    ``worker_max_attempts``) and never stop the batch.
    """
    from app.core.events.writer import OutboxEvent
    from app.modules.conversations.gateway.ingest import IngestService
    from app.modules.conversations.gateway.registry import get_adapter

    settings = get_settings()
    now = now or datetime.now(UTC)
    max_attempts = settings.worker_max_attempts
    result: dict = {"checked": 0, "processed": 0, "failed": 0, "dead": 0, "errors": []}
    stmt = (
        select(WebhookEvent)
        .where(
            WebhookEvent.processing_status.in_(("pending", "failed")),
            WebhookEvent.attempts < max_attempts,
        )
        .order_by(WebhookEvent.created_at)
        .limit(limit)
    )
    if tenant_id is not None:
        stmt = stmt.where(WebhookEvent.tenant_id == tenant_id)
    rows = (await session.execute(stmt)).scalars().all()
    result["checked"] = len(rows)
    for event in rows:
        adapter = get_adapter(event.provider or "")
        if adapter is None:
            await IngestService.mark_webhook_event_failed(
                session, event.id, ValueError(f"no adapter for channel {event.provider!r}")
            )
            await session.commit()
            result["failed"] += 1
            continue
        try:
            await bind_tenant(session, event.tenant_id)
            accepted = await IngestService.process_webhook_event(
                session,
                adapter=adapter,
                channel=event.provider,
                tenant_id=event.tenant_id,
                event_id=event.id,
                payload=dict(event.payload or {}),
            )
            await session.execute(
                sa_update(OutboxEvent)
                .where(
                    OutboxEvent.aggregate_type == "webhook",
                    OutboxEvent.aggregate_id == event.id,
                    OutboxEvent.event_type == "webhook.ingest",
                    OutboxEvent.processed_at.is_(None),
                )
                .values(processed_at=now)
            )
            await session.commit()
            result["processed"] += 1
            logger.info(
                "worker.webhook_processed tenant=%s event=%s accepted=%d",
                event.tenant_id, event.id, accepted,
            )
        except Exception as exc:  # noqa: BLE001 — one event must not stop the batch
            # No session.rollback() here: process_webhook_event runs
            # inside a SAVEPOINT, so its writes are already rolled back
            # and the caller's transaction is alive (its docstring
            # promises exactly that). A rollback would expire every
            # object the caller holds — including the `rows` list this
            # loop iterates — and a later sync attribute access on one
            # raises MissingGreenlet in async sessions.
            try:
                await IngestService.mark_webhook_event_failed(session, event.id, exc)
                await session.commit()
            except Exception:  # noqa: BLE001 — quarantine failing must not stop the batch
                pass
            result["failed"] += 1
            result["errors"].append(f"{event.id}: {type(exc).__name__}: {str(exc)[:200]}")
            logger.warning(
                "worker.webhook_failed tenant=%s event=%s err=%s",
                event.tenant_id, event.id, exc,
            )
    # 'dead' is counted from the rows this call quarantined past budget.
    if result["failed"]:
        dead = (
            await session.execute(
                select(WebhookEvent).where(
                    WebhookEvent.processing_status == "dead",
                    WebhookEvent.id.in_([e.id for e in rows]),
                )
            )
        ).scalars().all()
        result["dead"] = len(dead)
    return result


async def run_worker_cycle(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    webhook_limit: int = 10,
    outbound_limit: int | None = None,
    http_client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> dict:
    """One full worker pass for a tenant: inbound first, outbound second.

    Webhook events first so an agent reply queued by this very pass is
    delivered by the outbound drain that follows it. Either half
    failing is reported in its own key and never raises — the caller
    (``POST /api/jobs/run``) must keep serving the other clinics.
    """
    now = now or datetime.now(UTC)
    try:
        webhook = await drain_webhook_events(
            session, tenant_id=tenant_id, limit=webhook_limit, now=now
        )
    except Exception as exc:  # noqa: BLE001 — the outbound half still runs
        logger.exception("worker.webhook_drain_failed tenant=%s", tenant_id)
        webhook = {"checked": 0, "processed": 0, "failed": 0, "dead": 0,
                   "errors": [f"webhook drain failed: {exc}"]}
    try:
        whatsapp = await drain_outbound_whatsapp(
            session, tenant_id, limit=outbound_limit, http_client=http_client, now=now
        )
    except Exception as exc:  # noqa: BLE001 — report, don't raise into the cron
        logger.exception("worker.outbound_drain_failed tenant=%s", tenant_id)
        whatsapp = {"checked": 0, "sent": 0, "failed": 0, "blocked_window": 0,
                    "retried": 0, "unknown": 0, "skipped_no_credentials": False,
                    "errors": [f"outbound drain failed: {exc}"]}
    return {"webhook": webhook, "whatsapp": whatsapp}


__all__ = [
    "CLAIM_TIMEOUT_SECONDS",
    "RETRY_DELAYS_SECONDS",
    "classify_send_error",
    "drain_outbound_whatsapp",
    "drain_webhook_events",
    "resolve_whatsapp_credentials",
    "run_worker_cycle",
    "whatsapp_connection_status",
]
