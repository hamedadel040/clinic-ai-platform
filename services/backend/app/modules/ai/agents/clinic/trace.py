"""Agent-thinking traces — capture, store and purge.

One row per patient-agent turn (``AgentTrace``), written by
``run_clinic_turn`` for EVERY turn — a replied turn, a withheld turn,
a handover, a turn that never reached the model (medical gate, draft
commit, empty turn). The viewer (dashboard ``/traces``) reads them
back through ``GET /api/agent/traces``.

What a trace contains
---------------------
* ``transcript`` — the EXACT messages sent to the model, in order:
  the composed system prompt, the system-owned context lines, the
  retrieved knowledge, the thread history, the patient's message,
  every assistant tool-call message and every tool result. Image URLs
  are redacted to ``[image]`` before storage (a signed provider URL
  must never sit in a stored row).
* ``tool_calls`` — every tool call with its arguments, status and
  result (or error). Prefetched calls are marked ``prefetched``.
* ``decisions`` — every gate/verdict, in plain words: the medical-gate
  class (``emergency`` / ``medical`` / ``possibly_clinical`` /
  ``none``), the image-gate kind, the grounding verdict, the verifier
  verdict (``passed`` or the failure reason), the guardrail decision,
  the handover reason, the draft-commit outcome, the blocked reason.
  R7 (2026-12-07): a turn that blocked a draft also records
  ``blocked_check`` (grounding / numeric_gate / verifier / guardrail),
  ``blocked_value`` (the offending numeral or name, when the reason
  carries one), and ``rejected_draft`` (the withheld draft, first 500
  chars); a turn that fired a grounding-regen records
  ``grounding_regen`` (check, blocked_reason, offending_value,
  rejected_draft, the compact regen input, regen_failed) — even when
  the regen succeeded and the final reply passes, so a regen turn
  stays diagnosable afterwards.
* ``timings`` — per-stage seconds (client resolve, clinic/state load,
  medical gate, draft, context load, runner, grounding, verifier,
  state patch, handover packet) plus the runner's per-model-call and
  per-tool entries.
* ``latency_breakdown`` / ``total_latency_ms`` / ``budget_status`` —
  the end-to-end latency in milliseconds (inbound received -> reply
  committed): the queue/drain wait, the turn stages, each model call
  broken into its retry attempts, and the budget verdict (``ok`` /
  ``over_30s`` / ``over_60s`` / ``unknown``). A breach is recorded,
  never acted on.
* ``reasoning`` — the model's own thinking for the turn, verbatim,
  when the provider returned it separately from the reply. The
  transcript's assistant turns are the fallback record.
* ``tokens_in`` / ``tokens_out`` and the ``model`` id that served the
  turn; the final ``reply`` (or None when withheld).

PII handling
------------
Traces contain patient messages and phone numbers. They are
staff-only, tenant-scoped data: the read API requires a dashboard
Bearer <redacted> and filters on the caller's tenant (a foreign trace id
answers 404). The list view masks the phone to its last 4 digits; the
full phone is shown only on the single-trace detail read, where staff
need it to match the conversation. Traces are retained only as long
as the clinic keeps data — ``purge_old_traces`` deletes rows older
than the clinic's ``retention_days`` (default 30); run it from a
scheduled job, the same way the platform purges old messages. Traces
are append-only: nothing in the app updates a stored trace.
"""

from __future__ import annotations

import copy
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.models import AgentTrace, Clinic

logger = logging.getLogger(__name__)

#: A single message's content is capped at this many characters before
#: storage — a tool result can be long, and a trace row must stay a
#: readable record, not a dump. The cut is marked, never silent.
_MAX_MESSAGE_CHARS = 12000

#: The model's reasoning is capped the same way: a thinking model can
#: reason at length, and the trace row must stay readable.
_MAX_REASONING_CHARS = 12000

#: Image URLs in the transcript are signed provider-fetchable URLs:
#: redact the value, keep the fact that an image rode the call.
_IMAGE_URL_PLACEHOLDER = "[image]"


#: Arabic-Indic digits folded to Western digits before digit
#: extraction (same table as grounding.py): a phone typed as
#: ٠٥٥... must mask/match like the stored 055... row.
_ARABIC_INDIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _digits_only(value: str) -> str:
    """ASCII digits of ``value``, folding Arabic-Indic digits first."""
    folded = str(value).translate(_ARABIC_INDIC_DIGITS)
    return "".join(ch for ch in folded if "0" <= ch <= "9")


def mask_phone(phone: str | None) -> str | None:
    """A phone for list views: last 4 digits only (``••••••0001``)."""
    if not phone:
        return None
    digits = _digits_only(phone)
    if len(digits) <= 4:
        return "••••••" + digits
    return "••••••" + digits[-4:]


def sanitize_transcript(messages: list | None) -> list:
    """A storage-safe copy of the messages sent to the model.

    Image URLs (signed, provider-fetchable) become ``[image]``;
    over-long content is cut with a marker. Anything else is kept
    verbatim — the point of the viewer is to audit the EXACT input.
    """
    if not messages:
        return []
    out = []
    for message in messages:
        if not isinstance(message, dict):
            out.append({"role": "unknown", "content": str(message)[:_MAX_MESSAGE_CHARS]})
            continue
        item: dict = {"role": message.get("role")}
        content = message.get("content")
        if isinstance(content, str):
            item["content"] = _truncate(content)
        elif isinstance(content, list):
            # Multimodal user content: [{type: text, text}, {type:
            # image_url, image_url: {url}}] — redact the URL, keep the text.
            parts = []
            for part in content:
                if not isinstance(part, dict):
                    parts.append({"type": "unknown"})
                    continue
                if part.get("type") == "image_url":
                    parts.append({"type": "image_url", "image_url": {"url": _IMAGE_URL_PLACEHOLDER}})
                elif part.get("type") == "text":
                    parts.append({"type": "text", "text": _truncate(str(part.get("text") or ""))})
                else:
                    parts.append({"type": str(part.get("type"))})
            item["content"] = parts
        elif content is not None:
            item["content"] = _truncate(str(content))
        else:
            item["content"] = ""
        if message.get("tool_calls"):
            item["tool_calls"] = copy.deepcopy(message["tool_calls"])
        out.append(item)
    return out


def _truncate(text: str) -> str:
    if len(text) <= _MAX_MESSAGE_CHARS:
        return text
    return text[:_MAX_MESSAGE_CHARS] + f"\n[…قطع عند {_MAX_MESSAGE_CHARS} حرف…]"


def summarize_outcome(outcome) -> str:
    """One-word outcome for the list view, from the TurnOutcome."""
    if getattr(outcome, "handover_reason", None) is not None:
        return "handed_over"
    if getattr(outcome, "blocked_reason", None) is not None:
        return "withheld"
    if getattr(outcome, "reply", None):
        return "replied"
    if getattr(outcome, "blocked_reason", None) == "model_not_configured":
        return "no_model"
    return "empty"


async def record_turn_trace(
    session: AsyncSession,
    *,
    params,
    outcome,
) -> AgentTrace | None:
    """Persist one turn's trace. Best-effort: never fails the turn.

    The row is added to the caller's session and flushed (not
    committed) — the caller (WhatsApp fan-out, simulator) owns the
    commit, so a trace lives or dies with the turn's own transaction.
    Returns the row, or None when there was nothing to store / the
    store failed.
    """
    try:
        trace_payload = getattr(outcome, "trace", None) or {}
        clinic = (
            await session.execute(
                select(Clinic).where(Clinic.tenant_id == params.tenant_id)
            )
        ).scalar_one_or_none()
        reasoning = getattr(outcome, "reasoning", None)
        if reasoning is not None and len(reasoning) > _MAX_REASONING_CHARS:
            reasoning = (
                reasoning[:_MAX_REASONING_CHARS]
                + f"\n[…قطع عند {_MAX_REASONING_CHARS} حرف…]"
            )
        row = AgentTrace(
            tenant_id=params.tenant_id,
            clinic_id=clinic.id if clinic is not None else None,
            conversation_id=params.conversation_id,
            run_id=getattr(outcome, "run_id", None),
            inbound_message_id=params.inbound_message_id,
            patient_phone=params.patient_phone,
            patient_name=params.patient_name,
            channel=params.channel,
            model=(trace_payload.get("model")
                   or (getattr(outcome, "timings", None) or {}).get("model")),
            tokens_in=int(getattr(outcome, "tokens_in", 0) or 0),
            tokens_out=int(getattr(outcome, "tokens_out", 0) or 0),
            transcript=sanitize_transcript(trace_payload.get("transcript")),
            tool_calls=list(trace_payload.get("tool_calls") or []),
            decisions=dict(trace_payload.get("decisions") or {}),
            timings=dict(getattr(outcome, "timings", None) or {}),
            latency_breakdown=dict(getattr(outcome, "latency_breakdown", None) or {}),
            total_latency_ms=getattr(outcome, "total_latency_ms", None),
            budget_status=getattr(outcome, "budget_status", None) or "unknown",
            reasoning=reasoning,
            reply=getattr(outcome, "reply", None),
            outcome=summarize_outcome(outcome),
        )
        session.add(row)
        await session.flush()
        return row
    except Exception:  # noqa: BLE001 — trace storage must not fail the turn
        logger.exception("clinic.trace_store_failed")
        return None


async def purge_old_traces(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    retention_days: int,
) -> int:
    """Delete traces older than ``retention_days`` for one tenant.

    Returns the number deleted. The clinic's own ``retention_days``
    (default 30) is the value to pass; wire this into the same
    scheduled cleanup that purges old messages.
    """
    cutoff = datetime.now(UTC) - timedelta(days=max(int(retention_days or 30), 1))
    result = await session.execute(
        delete(AgentTrace).where(
            AgentTrace.tenant_id == tenant_id,
            AgentTrace.created_at < cutoff,
        )
    )
    return int(result.rowcount or 0)
