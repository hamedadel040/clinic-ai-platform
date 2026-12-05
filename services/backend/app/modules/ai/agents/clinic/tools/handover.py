"""Handover tool: handover_to_human (clinic).

Ported from the store agent's ``tools/support.py`` (same shape, same
idempotent writer, same settings gate) with one new reason: ``medical``
(any diagnosis / prescription / dosage / "what should I take" question
hands over immediately, without trying tools first).

The conversation id comes from the server-bound context, never from the
model. The gate reads the clinic's own ``handoff_enabled`` flag (the
store read ``customer_agent.handoff_enabled`` from the settings
service). Failure-path handovers (grounding failure, timeout, sensitive
image) are NOT gated — they protect the patient from silence and must
always fire; only the model's own decision to hand over is gated.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.definition import HANDOVER_REASONS
from app.modules.ai.agents.clinic.tools._shared import ToolContext, _parse_bound_id


class HandoverToHumanArgs(BaseModel):
    # NOT _StrictArgs, on purpose (same as the store agent). Models
    # habitually add `conversation_id` / `customer_id` from context; the
    # scope is bound server-side and an extra one is DROPPED before the
    # handler. Rejecting the call over a harmless extra field would fail
    # the escalation itself, and escalation is the safety net.
    reason: Literal["complex_problem", "missing_data", "customer_request", "complaint", "medical", "emergency"]
    summary: str = Field(min_length=1, max_length=1000)


async def _handover_to_human(
    ctx: ToolContext,
    *,
    reason: str,
    summary: str,
) -> dict:
    """The MODEL's escalation decision, executed server-side."""
    if reason not in HANDOVER_REASONS:
        raise DomainError(f"unknown handover reason: {reason}")
    conversation_id = _parse_bound_id(ctx.conversation_id)
    if conversation_id is None:
        raise DomainError("no conversation bound to this tool call")

    if not ctx.handoff_enabled:
        return {
            "status": "handover_disabled",
            "reason": reason,
            "message": "Handover to human staff is disabled in settings.",
        }

    from app.modules.ai.handover import request_human_takeover

    await request_human_takeover(
        ctx.session,
        ctx.tenant_id,
        conversation_id=conversation_id,
        reason=reason,
        note=summary,
    )
    # Data only — NO instructions here. The farewell behavior lives in the
    # system prompt.
    return {
        "status": "handover_recorded",
        "reason": reason,
    }
