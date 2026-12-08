"""Clinic platform backend — FastAPI app.

Hosts two things:

1. The unified inbox module (``app.modules.conversations`` — verbatim
   copy from repo ``7ari9aa-bot/system-sales``), mounted at the root:
   staff inbox + SSE stream + social + pages + WhatsApp flows, channel
   webhooks, public webchat, and message templates.
2. The clinic agent (kind ``clinic`` — ``app.modules.ai.agents.clinic``):
   one-turn chat endpoint ``POST /agent/clinic/chat``.

Auth (sale-readiness audit §3c, fixed 2026-12-05): the inbox routers
take a verified Bearer staff token (``app.modules.identity.deps`` —
the token's tenant is authoritative; ``X-Tenant-Id`` / ``X-User-Id`` /
``X-Role`` / ``X-Permissions`` headers are ignored). ``POST
/agent/clinic/chat`` and ``POST /agent/clinic/handback`` take either a
staff Bearer token (token tenant authoritative) or the shared service
token ``AGENT_SERVICE_TOKEN`` (``X-Agent-Service-Token`` header) for
server-to-server calls. Channel webhooks verify the provider signature
(``app.modules.conversations.gateway`` adapters, fail closed without a
secret); the webhook worker and the dashboard simulator run agent turns
in-process and never call these endpoints over HTTP.
"""

from __future__ import annotations

import hmac
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, model_validator

from app.core.config import get_settings, validate_auth_secret
from app.core.errors import (
    ConflictError,
    DomainError,
    ExternalProviderError,
    InvalidCursorError,
    NotFoundError,
    PermissionDeniedError,
    StorageUnavailableError,
    ValidationError,
)

# Import every model module so Base.metadata knows all tables before
# init_db() runs. (Importing the inbox router also pulls most of these
# in; the explicit list is what create_all depends on.)
import app.core.audit  # noqa: F401
import app.core.events.writer  # noqa: F401
import app.modules.ai.agents.clinic.models  # noqa: F401
import app.modules.ai.handover  # noqa: F401
import app.modules.conversations.models  # noqa: F401
import app.modules.customers.models  # noqa: F401
import app.modules.identity.models  # noqa: F401
import app.modules.operations.models  # noqa: F401
import app.modules.platform.models  # noqa: F401

from app.core.db import SessionLocal, init_db
from app.modules.conversations.router import (
    public_router,
    router as inbox_router,
    templates_router,
    webhook_router,
)
from app.routers.dashboard import router as dashboard_router
from app.routers.sync import router as sync_router

app = FastAPI(title="Clinic Platform Backend", version="0.1.0")

# CORS: the dashboard is a static SPA on Vercel (any *.vercel.app deployment
# of this project) plus local dev. Without this the browser blocks every
# cross-origin API call and the dashboard shows "Failed to fetch".
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https://([a-z0-9-]+\.)*vercel\.app|http://localhost:\d+|http://127\.0\.0\.1:\d+",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------- errors


def _domain_status(exc: DomainError) -> int:
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, PermissionDeniedError):
        return 403
    if isinstance(exc, ConflictError):
        return 409
    if isinstance(exc, (ValidationError, InvalidCursorError)):
        return 422
    if isinstance(exc, ExternalProviderError):
        return 502
    if isinstance(exc, StorageUnavailableError):
        return 503
    return 400


@app.exception_handler(DomainError)
async def _domain_error_handler(request: Request, exc: DomainError):
    return JSONResponse(
        status_code=_domain_status(exc),
        content={"detail": exc.message, "code": exc.code, "details": exc.details},
    )


# ---------------------------------------------------------------- startup


@app.on_event("startup")
async def _startup() -> None:
    # Fail closed FIRST: a weak AUTH_SECRET must stop the boot before
    # any table is created or any request is served (P0-1).
    validate_auth_secret()
    if get_settings().auto_create_tables:
        await init_db()


# ---------------------------------------------------------------- inbox


app.include_router(inbox_router)
app.include_router(webhook_router)
app.include_router(public_router)
app.include_router(templates_router)
app.include_router(dashboard_router)
app.include_router(sync_router)


@app.get("/health")
async def health() -> dict:
    """Liveness probe. (Readiness — DB + provider credentials — is not checked.)"""
    return {"status": "ok"}


@app.get("/files/{key:path}")
async def serve_file(key: str, request: Request):
    """Serve a stored media object — authenticated and tenant-scoped.

    Two ways in, both checked before a byte is served:

    * ``Authorization: Bearer <staff access token>`` whose tenant claim
      equals the key's owning tenant (``app.core.storage.tenant_from_key``);
    * ``?exp=&sig=`` — a signed URL minted by ``storage.signed_url()``
      (HMAC over key + expiry; works in ``<img>`` tags, which cannot send
      headers).

    A key with no computable owner (a legacy unscoped key, or a traversal
    attempt) is 404 — it can never be served to a guesser. With Supabase
    Storage configured the endpoint redirects (302) to a fresh short-lived
    signed URL; with the local dev fallback it streams the file itself.
    """
    from app.core.security import decode_token
    from app.core.storage import (
        SupabaseStorage,
        get_storage,
        tenant_from_key,
        verify_local_url,
    )

    owner = tenant_from_key(key)
    if owner is None or ".." in key.split("/") or "\\" in key:
        raise HTTPException(status_code=404, detail="file not found")

    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        try:
            payload = decode_token(auth_header[7:].strip())
        except ValueError:
            payload = None
        if (
            payload is not None
            and payload.get("type") == "access"
            and payload.get("tenant_id") == owner
        ):
            pass  # Bearer token, right tenant — authorized.
        else:
            # A Bearer token was presented but is invalid, expired, the
            # wrong type, or for another tenant: fail closed, do not fall
            # through to the query token.
            raise HTTPException(status_code=403, detail="forbidden")
    else:
        exp = request.query_params.get("exp")
        sig = request.query_params.get("sig")
        if exp is None and sig is None:
            raise HTTPException(status_code=401, detail="missing bearer <redacted> or signed url")
        if not verify_local_url(key, exp=exp, sig=sig):
            raise HTTPException(status_code=403, detail="invalid or expired signed url")

    storage = get_storage()
    if isinstance(storage, SupabaseStorage):
        return RedirectResponse(storage.signed_url(key), status_code=302)
    try:
        path = storage._path_for(key)
    except StorageUnavailableError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(path)


# ---------------------------------------------------------------- clinic agent


class ChatAttachment(BaseModel):
    mime_type: str | None = None
    storage_key: str | None = None


class ChatRequest(BaseModel):
    """One clinic-agent turn. Runs the turn and persists the exchange.

    The inbound message and the agent's reply are stored in the inbox
    (via ``ConversationService.add_message``) so the next turn can load
    them as history — without persistence the agent would see every
    turn as the first one. The webhook path persists the same way
    (ingest stores the inbound row before fanning out).
    """

    tenant_id: str | None = None
    conversation_id: str | None = None
    patient_phone: str = Field(min_length=3, max_length=31)
    patient_name: str | None = None
    channel: str = "whatsapp"
    text: str | None = None
    content_type: str | None = None
    attachments: list[ChatAttachment] = Field(default_factory=list)
    transcript: str | None = None
    image_urls: dict[str, str] = Field(default_factory=dict)


class ChatResponse(BaseModel):
    reply: str | None
    media: list[dict] = Field(default_factory=list)
    grounding: str = "skipped_no_facts"
    blocked_reason: str | None = None
    handed_over: bool = False
    handover_reason: str | None = None
    handover_packet: dict | None = None
    state_version: int = 0
    tool_calls: list[dict] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    # Latency instrumentation (see turn.TurnOutcome.timings): per-stage
    # seconds for this turn, plus endpoint_s (persistence around it).
    timings: dict = Field(default_factory=dict)


@app.get("/agent/clinic/tools")
async def clinic_tools() -> dict:
    """The clinic agent's closed tool vocabulary (names only)."""
    from app.modules.ai.agents.clinic.definition import CLINIC_TOOLS

    return {"tools": list(CLINIC_TOOLS)}

@dataclass
class AgentCaller:
    """Who may drive the agent over HTTP.

    * Staff (``is_service=False``): a signed-in dashboard user;
      ``tenant_id`` is the token's tenant and is authoritative.
    * Service (``is_service=True``): a server-to-server caller holding
      ``AGENT_SERVICE_TOKEN``; ``tenant_id`` is None and the tenant
      comes from the request body (the service is trusted to name it).
    """

    tenant_id: uuid.UUID | None
    is_service: bool = False


async def require_agent_caller(request: Request) -> AgentCaller:
    """Auth for ``POST /agent/clinic/chat`` and ``/agent/clinic/handback``.

    A Bearer staff token wins when present — an invalid one is a 401,
    never a silent fall-through to the service token. Otherwise a valid
    ``X-Agent-Service-Token`` (``AGENT_SERVICE_TOKEN`` env, constant-time
    compare, fail closed when unset) admits a service caller. Anything
    else is 401. Webhook-originated turns never reach this endpoint (the
    webhook worker runs the turn in-process) and the dashboard simulator
    uses ``POST /api/agent/simulate`` with its own Bearer auth, so no
    legitimate in-repo caller needs the unauthenticated path.
    """
    from app.modules.identity.deps import authenticate_staff

    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        async with SessionLocal() as session:
            _user, tenant_id, _role = await authenticate_staff(request, session)
        return AgentCaller(tenant_id=tenant_id, is_service=False)
    service_token = request.headers.get("x-agent-service-token") or ""
    if service_token:
        expected = get_settings().agent_service_token
        if not expected or not hmac.compare_digest(
            service_token.encode(), expected.encode()
        ):
            raise HTTPException(status_code=401, detail="invalid service token")
        return AgentCaller(tenant_id=None, is_service=True)
    raise HTTPException(
        status_code=401, detail="missing bearer token or service token"
    )


def _agent_tenant_id(
    caller: AgentCaller,
    body_tenant_id: str | None,
    header_tenant_id: str | None,
) -> uuid.UUID:
    """The tenant an agent call runs under.

    Staff: the token tenant is authoritative — a body/header tenant that
    disagrees is a cross-tenant attempt (403). Service: the caller names
    the tenant (body, then header, then the default).
    """
    if caller.is_service:
        raw = body_tenant_id or header_tenant_id or get_settings().default_tenant_id
        try:
            return uuid.UUID(raw)
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid tenant_id")
    requested = body_tenant_id or header_tenant_id
    if requested is not None:
        try:
            requested_id = uuid.UUID(requested)
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid tenant_id")
        if requested_id != caller.tenant_id:
            raise HTTPException(
                status_code=403,
                detail="tenant mismatch: the token tenant is authoritative",
            )
    assert caller.tenant_id is not None
    return caller.tenant_id


@app.post("/agent/clinic/chat", response_model=ChatResponse)
async def clinic_chat(
    body: ChatRequest,
    caller: AgentCaller = Depends(require_agent_caller),
    x_tenant_id: str | None = Header(default=None),
) -> ChatResponse:
    """Run one clinic-agent turn for a patient message."""
    _endpoint_started = time.monotonic()
    _endpoint_timings: dict = {}
    from app.modules.ai.agents.clinic.models import Clinic
    from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
    from app.modules.ai.handover import request_human_takeover
    from app.modules.conversations.service import ConversationService
    from app.modules.customers.service import CustomerService
    from sqlalchemy import select

    tenant_id = _agent_tenant_id(caller, body.tenant_id, x_tenant_id)
    conversation_id = uuid.UUID(body.conversation_id) if body.conversation_id else uuid.uuid4()

    async with SessionLocal() as session:
        clinic = (
            await session.execute(select(Clinic).where(Clinic.tenant_id == tenant_id))
        ).scalar_one_or_none()
        if clinic is None:
            raise HTTPException(
                status_code=404,
                detail="no clinic configured for this tenant — seed one first (see README)",
            )

        # The conversation row the agent state is keyed by (created on
        # first contact; the patient identity is the phone, server-bound).
        customer = await CustomerService.get_or_create_by_identity(
            session,
            tenant_id,
            channel=body.channel,
            external_id=body.patient_phone,
            name=body.patient_name,
        )
        conversation = await ConversationService.get_or_create(
            session, tenant_id, customer_id=customer.id, channel=body.channel
        )
        conversation_id = conversation.id

        # Handback flag (report §10 item 5): a thread that is
        # waiting_human belongs to the staff member, not the agent.
        # The agent stays quiet until someone hands it back (the
        # handback endpoint below, or the inbox setting the status to
        # "open"). The inbound message is still stored above, so staff
        # see it.
        if conversation.status == "waiting_human":
            await session.commit()
            return ChatResponse(
                reply=None,
                blocked_reason="awaiting_human",
                state_version=0,
            )

        agent_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"clinic-agent:{tenant_id}")
        # Persist the inbound row FIRST: the turn loads history excluding
        # this id, and the thread keeps a record even if the turn fails.
        _t0 = time.monotonic()
        inbound_id = None
        if (body.text or "").strip():
            try:
                inbound = await ConversationService.add_message(
                    session,
                    tenant_id,
                    conversation_id=conversation.id,
                    direction="inbound",
                    sender_type="customer",
                    body=body.text,
                    content_type=body.content_type or "text",
                )
                inbound_id = inbound.id
            except Exception:
                # Persistence must not fail the turn itself.
                inbound_id = None
        _endpoint_timings["persist_inbound_s"] = round(time.monotonic() - _t0, 3)
        _t0 = time.monotonic()
        outcome = await run_clinic_turn(
            session,
            TurnInput(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                agent_id=agent_id,
                patient_phone=body.patient_phone,
                patient_name=body.patient_name,
                inbound_message_id=inbound_id,
                body=body.text,
                content_type=body.content_type,
                attachments=[(a.mime_type or "", a.storage_key) for a in body.attachments],
                transcript=body.transcript,
                image_urls=dict(body.image_urls),
                # The chat/simulator endpoint is not WhatsApp: pass
                # channel="chat" so no WhatsApp jobs are enqueued from
                # these turns (P1-11 channel-aware enqueueing).
                channel="chat",
                clinic_timezone=clinic.timezone,
            ),
        )

        _endpoint_timings["turn_s"] = round(time.monotonic() - _t0, 3)
        _t0 = time.monotonic()
        # Record LLM usage with the real model + rate (G10 fix; the
        # chat endpoint previously recorded nothing at all).
        if outcome.tokens_in or outcome.tokens_out:
            from datetime import datetime
            from zoneinfo import ZoneInfo

            from app.modules.ai.agents.clinic.costing import cost_usd
            from app.modules.ai.agents.clinic.models import LlmUsage

            _model = (outcome.timings or {}).get("model")
            try:
                session.add(LlmUsage(
                    tenant_id=tenant_id, clinic_id=clinic.id,
                    date=datetime.now(ZoneInfo(clinic.timezone or "Asia/Riyadh")).date().isoformat(),
                    purpose="chat", model=_model or "unknown",
                    tokens_in=outcome.tokens_in,
                    tokens_out=outcome.tokens_out,
                    cost_usd=cost_usd(_model, outcome.tokens_in, outcome.tokens_out),
                ))
            except Exception:
                pass
        handed_over = False
        handover_reason = None
        if outcome.blocked_reason == "model_not_configured":
            await session.rollback()
            raise HTTPException(
                status_code=503,
                detail="no LLM model client configured — set LLM_BASE_URL, LLM_API_KEY and LLM_MODEL",
            )
        if outcome.reply:
            # Store the reply so the next turn sees it as history. A
            # guardrail block here must not fail the response itself.
            try:
                await ConversationService.add_message(
                    session,
                    tenant_id,
                    conversation_id=conversation.id,
                    direction="outbound",
                    sender_type="ai",
                    body=outcome.reply,
                )
            except Exception:
                pass
        if outcome.handover_reason is not None:
            # Policy-level exits (sensitive/clinical image, grounding
            # failure, model failure): the patient hears the
            # model-generated handover reply — or nothing, when the model
            # could not produce a verified one — and a human takes the
            # thread. No canned line ever reaches the patient.
            reason = outcome.handover_reason
            if reason == "policy":
                reason = "complex_problem"
            await request_human_takeover(
                session,
                tenant_id,
                conversation_id=conversation_id,
                reason=reason,
                note=outcome.handover_note,
                packet=outcome.handover_packet,
            )
            handed_over = True
            handover_reason = reason
        await session.commit()

        return ChatResponse(
            reply=outcome.reply,
            media=outcome.media,
            grounding=outcome.grounding,
            blocked_reason=outcome.blocked_reason,
            handed_over=handed_over,
            handover_reason=handover_reason,
            handover_packet=outcome.handover_packet,
            state_version=outcome.state_version,
            tool_calls=[
                {"name": call.get("name"), "status": call.get("status")}
                for call in outcome.tool_calls_made
            ],
            tokens_in=outcome.tokens_in,
            tokens_out=outcome.tokens_out,
            timings={
                **(outcome.timings or {}),
                "endpoint_s": {
                    **_endpoint_timings,
                    "post_turn_s": round(time.monotonic() - _t0, 3),  # reply persist + handover + commit
                    "total_s": round(time.monotonic() - _endpoint_started, 3),
                },
            },
        )


class HandbackRequest(BaseModel):
    tenant_id: str | None = None
    conversation_id: str | None = None
    # Phone-based handback (nightly smoke eval reset): the eval script
    # knows test phones, not conversation ids. Resolved through the
    # same customer/conversation lookup the chat endpoint uses, so the
    # thread the agent would answer on is the one reopened.
    patient_phone: str | None = None
    channel: str = "whatsapp"

    @model_validator(mode="after")
    def _require_exactly_one_target(self):
        targets = [self.conversation_id, self.patient_phone]
        if sum(t is not None for t in targets) != 1:
            raise ValueError(
                "pass exactly one of conversation_id or patient_phone"
            )
        return self


@app.post("/agent/clinic/handback")
async def clinic_handback(
    body: HandbackRequest,
    caller: AgentCaller = Depends(require_agent_caller),
    x_tenant_id: str | None = Header(default=None),
) -> dict:
    """Hand a waiting_human thread back to the agent (report §10 item 5).

    Staff use this (or the inbox status change) after taking over: the
    conversation returns to "open" and any open handover rows are
    closed, so the agent answers the next patient message again.

    The thread can be named by ``conversation_id`` or, for server
    callers that only know the patient (the nightly smoke eval reset),
    by ``patient_phone`` (+ ``channel``): the latest non-closed thread
    for that patient is reopened. A phone with no thread is a no-op
    success (``status: "none"``) so the reset is idempotent.
    """
    from sqlalchemy import select

    from app.modules.ai.handover import Handover
    from app.modules.conversations.models import Conversation
    from app.modules.conversations.service import ConversationService
    from app.modules.customers.service import CustomerService

    tenant_id = _agent_tenant_id(caller, body.tenant_id, x_tenant_id)
    async with SessionLocal() as session:
        if body.conversation_id is not None:
            conversation_id = uuid.UUID(body.conversation_id)
            conversation = await ConversationService.get(session, tenant_id, conversation_id)
            if conversation is None:
                raise HTTPException(status_code=404, detail="conversation not found")
        else:
            customer = await CustomerService.find_by_identity(
                session, tenant_id, body.channel, body.patient_phone
            )
            if customer is None:
                # No thread exists for this phone yet: nothing to reopen.
                return {
                    "conversation_id": None,
                    "status": "none",
                    "handovers_closed": 0,
                }
            conversation = (
                await session.execute(
                    select(Conversation)
                    .where(
                        Conversation.tenant_id == tenant_id,
                        Conversation.customer_id == customer.id,
                        Conversation.channel == body.channel,
                        Conversation.status != "closed",
                    )
                    .order_by(Conversation.last_message_at.desc().nullslast())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if conversation is None:
                return {
                    "conversation_id": None,
                    "status": "none",
                    "handovers_closed": 0,
                }
            conversation_id = conversation.id
        if conversation.status == "waiting_human":
            await ConversationService.set_status(
                session, tenant_id, conversation.id, "open"
            )
        open_handovers = (
            await session.execute(
                select(Handover).where(
                    Handover.tenant_id == tenant_id,
                    Handover.conversation_id == conversation_id,
                    Handover.status == "open",
                )
            )
        ).scalars().all()
        for handover in open_handovers:
            handover.status = "closed"
        await session.commit()
        return {
            "conversation_id": str(conversation.id),
            "status": "open",
            "handovers_closed": len(open_handovers),
        }


# ---------------------------------------------------------------- dev helpers


class DevTokenRequest(BaseModel):
    user_id: str | None = None
    tenant_id: str | None = None
    role: str | None = "owner"


@app.post("/auth/dev-token")
async def dev_token(body: DevTokenRequest) -> dict:
    """Mint a staff access token. DEV ONLY — 404 unless DEV_MODE=true."""
    if not get_settings().dev_mode:
        raise HTTPException(status_code=404, detail="not found")
    from app.core.security import create_access_token

    user_id = uuid.UUID(body.user_id) if body.user_id else uuid.uuid4()
    tenant_id = uuid.UUID(body.tenant_id or get_settings().default_tenant_id)
    return {
        "access_token": create_access_token(user_id, tenant_id, role=body.role),
        "token_type": "bearer",
        "user_id": str(user_id),
        "tenant_id": str(tenant_id),
    }
