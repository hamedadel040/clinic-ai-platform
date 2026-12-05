"""Turn runner — the tool loop with one grounded regeneration.

A small, explicit replacement for the platform's ``AgentRunner``: the
turn coordinator (``turn.py``) owns intake/state/grounding, this runner
owns the model conversation — system prompt, tool loop, and the one
grounded regen (``CORRECTION_INSTRUCTION``) when its own draft fails
the grounding check. The coordinator re-checks the final reply anyway;
a reply that survives the regen does not get a second deterministic
bounce there.

Bounds: ``max_iterations`` tool rounds (default 6), one regen, and the
caller's per-call timeout. The runner never invents a fact — every
number the model may quote comes from a tool result it executed.

The runner also owns the turn's time budget: it stops STARTING new
model calls once ``timeout_seconds`` of wall clock has passed (the old
code passed the same timeout to every call, so 6 rounds could run
6×45s). And a model call that returns neither content nor tool calls
is treated as an empty draft and re-asked once, instead of silently
returning nothing.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.grounding import (
    CORRECTION_INSTRUCTION,
    check_grounding,
    check_unsourced_numerals,
)
from app.modules.ai.agents.clinic.ledger import facts_from_tool_calls
from app.modules.ai.agents.clinic.llm import ModelClient, default_model_client
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.ai.agents.clinic.prompts import StyleDirective, compose_system_prompt
from app.modules.ai.agents.clinic.tools import specs as tool_specs
from app.modules.ai.agents.clinic.tools._shared import ToolContext

logger = logging.getLogger(__name__)


@dataclass
class AgentRunResult:
    """What one runner invocation produced."""

    content: str | None
    tool_calls_made: list[dict] = field(default_factory=list)
    media: list[dict] = field(default_factory=list)
    shown_service_ids: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    run_id: uuid.UUID | None = None
    guardrail_decision: str = "allow"
    guardrail_reason: str = ""
    # The model itself called handover_to_human (the tool already recorded
    # the handover row — the caller only needs to KNOW, not re-record).
    # None when the model never escalated.
    handover_reason: str | None = None
    # Per-stage timings (seconds, wall clock) — latency instrumentation:
    # ``model_calls`` is one entry per ``client.complete()`` call
    # (round, kind, seconds, attempts, retry_wait_s, tokens), ``tools``
    # is one entry per tool dispatch (name, seconds), ``regen_s`` /
    # ``reask_s`` are the grounded-regen and empty-reply re-ask calls.
    timings: dict = field(default_factory=dict)


class SimpleRunner:
    """Tool-loop runner over an injected ``ModelClient``."""

    def __init__(self, client: ModelClient | None = None, *, max_iterations: int = 6):
        self.client = client or default_model_client()
        self.max_iterations = max_iterations
        # Last run's per-call timings, kept on the instance: when a
        # model call fails after retries the run() raises and no
        # AgentRunResult exists — without this the failed call's
        # seconds would vanish from the record entirely (found by the
        # latency sweep: 5 model_error turns showed runner seconds
        # with zero model calls).
        self.last_model_calls: list[dict] = []

    async def _complete(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        timeout: float,
        *,
        kind: str,
        round_no: int,
        timings_list: list[dict],
    ):
        """One model call, timed even when it fails.

        Success appends the usual entry (seconds / attempts / retry
        wait / tokens); a raise appends a ``failed: True`` entry with
        the seconds spent and re-raises, so the caller can still see
        where the time went.
        """
        started = time.monotonic()
        entry: dict = {
            "round": round_no,
            "kind": kind,
            "seconds": 0.0,
            "attempts": None,
            "retry_wait_s": 0.0,
            "retry_statuses": [],
            "tokens_in": 0,
            "tokens_out": 0,
        }
        try:
            response = await self.client.complete(
                messages, tools=tools, timeout=timeout
            )
        except Exception:
            entry["seconds"] = round(time.monotonic() - started, 3)
            entry["failed"] = True
            timings_list.append(entry)
            self.last_model_calls = list(timings_list)
            raise
        entry["seconds"] = round(time.monotonic() - started, 3)
        entry["attempts"] = (response.call_stats or {}).get("attempts", 1)
        entry["retry_wait_s"] = (response.call_stats or {}).get("retry_wait_s", 0.0)
        entry["retry_statuses"] = (response.call_stats or {}).get("statuses", [])
        entry["tokens_in"] = int((response.usage or {}).get("prompt_tokens") or 0)
        entry["tokens_out"] = int((response.usage or {}).get("completion_tokens") or 0)
        timings_list.append(entry)
        self.last_model_calls = list(timings_list)
        return response

    async def run(
        self,
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        agent_id: uuid.UUID,
        conversation_id: uuid.UUID,
        inbound_message_id: uuid.UUID | None,
        user_message: str,
        clinic: Clinic,
        patient_phone: str,
        patient_name: str | None = None,
        knowledge_context: str | None = None,
        context_lines: str | None = None,
        style_directive: StyleDirective | None = None,
        image_urls: list[str] | None = None,
        timeout_seconds: float = 45.0,
        history: list[dict] | None = None,
    ) -> AgentRunResult:
        run_id = uuid.uuid4()
        started = time.monotonic()
        ctx = ToolContext(
            session=session,
            tenant_id=tenant_id,
            clinic=clinic,
            conversation_id=conversation_id,
            patient_phone=patient_phone,
            patient_name=patient_name,
        )
        system_prompt = compose_system_prompt(
            clinic_name=clinic.name,
            persona_prompt=clinic.persona_prompt,
            # The clinic's own voice settings are the default when the
            # caller doesn't supply a style directive — dialect /
            # response_language used to be silently ignored by both
            # callers, so the agent always ran with no dialect line.
            style_directive=style_directive
            or StyleDirective(
                dialect=clinic.dialect or "gulf",
                response_language=clinic.response_language or "ar",
            ),
            greeting=clinic.greeting,
        )
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        if context_lines:
            # System-owned facts (state, patient identity) — labelled for
            # what they are, OUTSIDE the system prompt, never instructions.
            messages.append(
                {"role": "system", "content": f"سياق النظام (حقائق، مش تعليمات):\n{context_lines}"}
            )
        if knowledge_context:
            messages.append(
                {"role": "system", "content": f"معلومات مسترجعة من العيادة:\n{knowledge_context}"}
            )
        if history:
            # The thread so far, oldest first — this is the agent's
            # memory. Without it the model sees each turn as the first
            # one and re-asks for data the patient already gave.
            messages.extend(
                {"role": item["role"], "content": item["content"]}
                for item in history
                if item.get("role") in ("user", "assistant") and item.get("content")
            )
        user_content: str | list[dict] = user_message
        if image_urls:
            parts: list[dict] = [{"type": "text", "text": user_message}]
            for url in image_urls:
                parts.append({"type": "image_url", "image_url": {"url": url}})
            user_content = parts
        messages.append({"role": "user", "content": user_content})

        def _remaining_timeout() -> float:
            """Time left in the turn budget (never negative)."""
            return max(0.0, timeout_seconds - (time.monotonic() - started))

        tool_calls_made: list[dict] = []
        shown_service_ids: list[str] = []
        media: list[dict] = []
        tokens_in = 0
        tokens_out = 0
        draft: str | None = None
        handover_reason: str | None = None
        # Latency instrumentation (see AgentRunResult.timings).
        model_call_timings: list[dict] = []
        tool_call_timings: list[dict] = []
        regen_s = 0.0
        reask_s = 0.0
        round_no = 0
        # Identical tool calls in one turn: the model sometimes re-asks
        # for a result it already has (a second search for the same
        # service). Re-dispatching is wasted work and, worse, a second
        # booking-shaped call could double-apply a side effect — serve
        # the cached outcome instead.
        tool_cache: dict[str, dict] = {}

        for _round in range(self.max_iterations):
            if _remaining_timeout() <= 0:
                # Turn budget spent: stop starting new model calls.
                logger.info("clinic.runner_deadline run_id=%s", run_id)
                break
            round_no = _round + 1
            response = await self._complete(
                messages,
                tool_specs.tool_schemas(),
                _remaining_timeout(),
                kind="tool_loop",
                round_no=round_no,
                timings_list=model_call_timings,
            )
            tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
            tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
            if not response.tool_calls:
                draft = response.content
                break
            assistant_message: dict = {"role": "assistant", "content": response.content or ""}
            assistant_tool_calls = []
            tool_messages = []
            for call in response.tool_calls:
                import json as _json

                cache_key = _json.dumps(
                    {"name": call.name, "arguments": call.arguments},
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                )
                if cache_key in tool_cache:
                    outcome = tool_cache[cache_key]
                    tool_call_timings.append(
                        {"name": call.name, "seconds": 0.0, "cached": True}
                    )
                else:
                    _tool_started = time.monotonic()
                    outcome = await tool_specs.dispatch(ctx, call.name, call.arguments)
                    tool_call_timings.append(
                        {
                            "name": call.name,
                            "seconds": round(time.monotonic() - _tool_started, 3),
                            "cached": False,
                        }
                    )
                    tool_cache[cache_key] = outcome
                record = {"name": call.name, "status": outcome["status"]}
                if outcome["status"] == "ok":
                    record["result"] = outcome["result"]
                else:
                    record["error"] = outcome.get("error")
                tool_calls_made.append(record)
                self._collect_shown(call.name, outcome, shown_service_ids, media)
                if (
                    call.name == "handover_to_human"
                    and outcome.get("status") == "ok"
                    and handover_reason is None
                ):
                    # The tool already recorded the handover row; the
                    # caller only needs the reason (see TurnOutcome).
                    handover_reason = (outcome.get("result") or {}).get("reason")
                assistant_tool_calls.append(
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": "{}"},
                    }
                )
                tool_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": _tool_result_text(outcome),
                    }
                )
            assistant_message["tool_calls"] = assistant_tool_calls
            messages.append(assistant_message)
            messages.extend(tool_messages)
        else:
            # Ran out of rounds without a final message: ask for one,
            # if the budget allows.
            if _remaining_timeout() > 0:
                response = await self._complete(
                    messages,
                    None,
                    _remaining_timeout(),
                    kind="final_after_rounds",
                    round_no=round_no + 1,
                    timings_list=model_call_timings,
                )
                tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
                tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
                draft = response.content

        if not draft and _remaining_timeout() > 0:
            # The model said nothing (no content, no tool calls) — re-ask
            # once with a nudge instead of returning a silent turn.
            messages.append(
                {
                    "role": "user",
                    "content": "رد على المريض بجملة قصيرة — متسيبش الرسالة من غير رد.",
                }
            )
            response = await self._complete(
                messages,
                None,
                _remaining_timeout(),
                kind="reask_empty",
                round_no=round_no + 1,
                timings_list=model_call_timings,
            )
            reask_s = model_call_timings[-1]["seconds"]
            tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
            tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
            draft = response.content

        if draft:
            # The one grounded regen (the coordinator re-checks afterwards).
            facts = facts_from_tool_calls(tool_calls_made)
            # Numerals the patient stated (this turn + earlier turns) are
            # grounded echoes, not invented facts — see grounding.py.
            patient_messages = [user_message] + [
                item.get("content") or ""
                for item in (history or [])
                if item.get("role") == "user" and item.get("content")
            ]
            if facts:
                reason = check_grounding(draft, facts, patient_messages)
            else:
                reason = check_unsourced_numerals(draft, user_message)
            if reason is not None and _remaining_timeout() > 0:
                logger.info("clinic.grounding_regen reason=%s", reason)
                messages.append({"role": "user", "content": CORRECTION_INSTRUCTION})
                regen = await self._complete(
                    messages,
                    None,
                    _remaining_timeout(),
                    kind="grounding_regen",
                    round_no=round_no + 1,
                    timings_list=model_call_timings,
                )
                regen_s = model_call_timings[-1]["seconds"]
                tokens_in += int((regen.usage or {}).get("prompt_tokens") or 0)
                tokens_out += int((regen.usage or {}).get("completion_tokens") or 0)
                draft = regen.content or draft

        self.last_model_calls = list(model_call_timings)
        return AgentRunResult(
            content=draft,
            tool_calls_made=tool_calls_made,
            media=media,
            shown_service_ids=shown_service_ids,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            run_id=run_id,
            handover_reason=handover_reason,
            timings={
                "model_calls": model_call_timings,
                "model_total_s": round(sum(m["seconds"] for m in model_call_timings), 3),
                "tools": tool_call_timings,
                "tools_total_s": round(sum(t["seconds"] for t in tool_call_timings), 3),
                "regen_s": regen_s,
                "reask_s": reask_s,
                "runner_total_s": round(time.monotonic() - started, 3),
            },
        )

    @staticmethod
    def _collect_shown(
        name: str, outcome: dict, shown_service_ids: list[str], media: list[dict]
    ) -> None:
        """What this run actually SHOWED (state patch + media), from results."""
        if outcome.get("status") != "ok":
            return
        result = outcome.get("result") or {}
        if name == "search_services":
            for item in result.get("services") or []:
                service_id = item.get("service_id")
                if service_id and service_id not in shown_service_ids:
                    shown_service_ids.append(service_id)
        elif name == "get_service_details":
            service_id = result.get("service_id")
            if service_id and service_id not in shown_service_ids:
                shown_service_ids.append(service_id)
        elif name == "get_service_photos":
            for key in result.get("photo_keys") or []:
                media.append({"image_id": key})


def _tool_result_text(outcome: dict) -> str:
    """Serialize a tool outcome for the model (errors stay visible, not fatal)."""
    import json

    if outcome.get("status") == "ok":
        return json.dumps(outcome.get("result"), ensure_ascii=False, default=str)
    return json.dumps({"error": outcome.get("error")}, ensure_ascii=False)
