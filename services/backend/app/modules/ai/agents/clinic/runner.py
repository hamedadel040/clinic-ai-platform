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
from app.modules.ai.agents.clinic.prefetch import run_prefetch
from app.modules.ai.agents.clinic.prompts import StyleDirective, compose_system_prompt
from app.modules.ai.agents.clinic.tools import specs as tool_specs
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from app.core.errors import DomainError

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
    # ``reask_s`` are the grounded-regen and empty-reply re-ask calls,
    # ``prefetch_s`` is the deterministic pre-fetch before round 1.
    timings: dict = field(default_factory=dict)


class SimpleRunner:
    """Tool-loop runner over an injected ``ModelClient``."""

    def __init__(self, client: ModelClient | None = None, *, max_iterations: int = 6):
        self.client = client or default_model_client()
        self.max_iterations = max_iterations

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
        # The booking being collected (service/doctor/day), when the
        # coordinator loaded one — the prefetch uses it to resolve the
        # service and the day without re-asking the model.
        pending_booking: dict | None = None,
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
        prefetch_s = 0.0
        round_no = 0

        def _build_timings() -> dict:
            """Timings snapshot — also attached to a model failure, so a
            turn that dies on retries still reports what it spent."""
            return {
                "model_calls": model_call_timings,
                "model_total_s": round(sum(m["seconds"] for m in model_call_timings), 3),
                "tools": tool_call_timings,
                "tools_total_s": round(sum(t["seconds"] for t in tool_call_timings), 3),
                "regen_s": regen_s,
                "reask_s": reask_s,
                "prefetch_s": prefetch_s,
                "runner_total_s": round(time.monotonic() - started, 3),
            }

        def _attach_timings(exc: Exception) -> None:
            """Carry the partial timings on a model failure (read by the
            coordinator, which reports them instead of losing the whole
            turn's breakdown to the exception)."""
            exc.runner_timings = _build_timings()  # type: ignore[attr-defined]

        # Identical tool calls in one turn: the model sometimes re-asks
        # for a result it already has (a second search for the same
        # service). Re-dispatching is wasted work and, worse, a second
        # booking-shaped call could double-apply a side effect — serve
        # the cached outcome instead.
        tool_cache: dict[str, dict] = {}

        # Deterministic pre-fetch (see prefetch.py): the lookups this
        # turn would need anyway — service search, and free slots for a
        # booking — run with the REAL tools before the first model call,
        # so the model answers (or proposes) in one round instead of
        # searching first. The outcomes ride the transcript as genuine
        # tool calls with genuine results, and are recorded in
        # tool_calls_made, so grounding and the verifier see the same
        # facts as if the model had called the tools itself. The reply
        # is still composed live by the model — nothing here writes
        # patient-facing text.
        import json as _json

        _prefetch_started = time.monotonic()
        prefetched = await run_prefetch(
            ctx,
            user_message=user_message if isinstance(user_message, str) else "",
            pending_booking=pending_booking,
            clinic_timezone=clinic.timezone,
        )
        prefetch_s = round(time.monotonic() - _prefetch_started, 3)
        if prefetched:
            _prefetch_calls = []
            _prefetch_results = []
            for _index, _item in enumerate(prefetched):
                _call_id = f"prefetch-{uuid.uuid4().hex[:12]}-{_index}"
                _outcome = _item["outcome"]
                _cache_key = _json.dumps(
                    {"name": _item["name"], "arguments": _item["arguments"]},
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                )
                tool_cache[_cache_key] = _outcome
                tool_call_timings.append(
                    {
                        "name": _item["name"],
                        "seconds": _item.get("seconds", 0.0),
                        "cached": False,
                        "prefetched": True,
                    }
                )
                _record = {"name": _item["name"], "status": _outcome["status"]}
                if _outcome["status"] == "ok":
                    _record["result"] = _outcome["result"]
                else:
                    _record["error"] = _outcome.get("error")
                tool_calls_made.append(_record)
                self._collect_shown(
                    _item["name"], _outcome, shown_service_ids, media
                )
                _prefetch_calls.append(
                    {
                        "id": _call_id,
                        "type": "function",
                        "function": {
                            "name": _item["name"],
                            "arguments": _json.dumps(
                                _item["arguments"], ensure_ascii=False, default=str
                            ),
                        },
                    }
                )
                _prefetch_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": _call_id,
                        "content": _tool_result_text(_outcome),
                    }
                )
            messages.append(
                {"role": "assistant", "content": "", "tool_calls": _prefetch_calls}
            )
            messages.extend(_prefetch_results)

        for _round in range(self.max_iterations):
            if _remaining_timeout() <= 0:
                # Turn budget spent: stop starting new model calls.
                logger.info("clinic.runner_deadline run_id=%s", run_id)
                break
            round_no = _round + 1
            _call_started = time.monotonic()
            try:
                response = await self.client.complete(
                    messages, tools=tool_specs.tool_schemas(), timeout=_remaining_timeout()
                )
            except DomainError as exc:
                _attach_timings(exc)
                raise
            model_call_timings.append(
                {
                    "round": round_no,
                    "kind": "tool_loop",
                    "seconds": round(time.monotonic() - _call_started, 3),
                    "attempts": (response.call_stats or {}).get("attempts", 1),
                    "retry_wait_s": (response.call_stats or {}).get("retry_wait_s", 0.0),
                    "retry_statuses": (response.call_stats or {}).get("statuses", []),
                    "tokens_in": int((response.usage or {}).get("prompt_tokens") or 0),
                    "tokens_out": int((response.usage or {}).get("completion_tokens") or 0),
                }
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
                        # The REAL arguments, not "{}": the transcript is
                        # the model's own memory of what it called, and
                        # the gateway's Claude translation turns these
                        # into the tool_use inputs it reasons from. An
                        # empty-arguments echo made the model re-ask for
                        # results it already had.
                        "function": {
                            "name": call.name,
                            "arguments": _json.dumps(
                                call.arguments, ensure_ascii=False, default=str
                            ),
                        },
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
                _call_started = time.monotonic()
                try:
                    response = await self.client.complete(
                        messages, tools=None, timeout=_remaining_timeout()
                    )
                except DomainError as exc:
                    _attach_timings(exc)
                    raise
                model_call_timings.append(
                    {
                        "round": round_no + 1,
                        "kind": "final_after_rounds",
                        "seconds": round(time.monotonic() - _call_started, 3),
                        "attempts": (response.call_stats or {}).get("attempts", 1),
                        "retry_wait_s": (response.call_stats or {}).get("retry_wait_s", 0.0),
                        "retry_statuses": (response.call_stats or {}).get("statuses", []),
                        "tokens_in": int((response.usage or {}).get("prompt_tokens") or 0),
                        "tokens_out": int((response.usage or {}).get("completion_tokens") or 0),
                    }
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
            _call_started = time.monotonic()
            try:
                response = await self.client.complete(
                    messages, tools=None, timeout=_remaining_timeout()
                )
            except DomainError as exc:
                _attach_timings(exc)
                raise
            reask_s = round(time.monotonic() - _call_started, 3)
            model_call_timings.append(
                {
                    "round": round_no + 1,
                    "kind": "reask_empty",
                    "seconds": reask_s,
                    "attempts": (response.call_stats or {}).get("attempts", 1),
                    "retry_wait_s": (response.call_stats or {}).get("retry_wait_s", 0.0),
                    "retry_statuses": (response.call_stats or {}).get("statuses", []),
                    "tokens_in": int((response.usage or {}).get("prompt_tokens") or 0),
                    "tokens_out": int((response.usage or {}).get("completion_tokens") or 0),
                }
            )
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
                _call_started = time.monotonic()
                try:
                    regen = await self.client.complete(
                        messages, tools=None, timeout=_remaining_timeout()
                    )
                except DomainError as exc:
                    _attach_timings(exc)
                    raise
                regen_s = round(time.monotonic() - _call_started, 3)
                model_call_timings.append(
                    {
                        "round": round_no + 1,
                        "kind": "grounding_regen",
                        "seconds": regen_s,
                        "attempts": (regen.call_stats or {}).get("attempts", 1),
                        "retry_wait_s": (regen.call_stats or {}).get("retry_wait_s", 0.0),
                        "retry_statuses": (regen.call_stats or {}).get("statuses", []),
                        "tokens_in": int((regen.usage or {}).get("prompt_tokens") or 0),
                        "tokens_out": int((regen.usage or {}).get("completion_tokens") or 0),
                    }
                )
                tokens_in += int((regen.usage or {}).get("prompt_tokens") or 0)
                tokens_out += int((regen.usage or {}).get("completion_tokens") or 0)
                draft = regen.content or draft

        return AgentRunResult(
            content=draft,
            tool_calls_made=tool_calls_made,
            media=media,
            shown_service_ids=shown_service_ids,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            run_id=run_id,
            handover_reason=handover_reason,
            timings=_build_timings(),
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
