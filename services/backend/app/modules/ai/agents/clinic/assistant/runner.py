"""Clinic Assistant runner — a small tool loop (DESIGN.md §3.3).

Modeled on the patient agent's ``SimpleRunner`` but smaller: no
prefetch, no booking state machine, no handover, no writes. The
backend is stateless per turn — history is client-held (the dashboard
sends the last ≤8 turns) and no assistant chat rows are persisted.

Bounds: at most 6 tool rounds, one grounded regen, one empty-reply
re-ask, and a 45 s turn deadline. The runner stops STARTING new model
calls once the budget is spent. The runner never invents a fact: every
number the model may quote comes from a tool result it executed this
turn — enforced by ``grounding`` after the draft (``check_grounding``
when the run has tool facts, ``check_unsourced_numerals`` when it has
none), with one regen using ``CORRECTION_INSTRUCTION`` and a
``grounding_failed`` outcome on the second failure.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from app.modules.ai.agents.clinic.grounding import (
    CORRECTION_INSTRUCTION,
    check_grounding,
    check_unsourced_numerals,
)
from app.modules.ai.agents.clinic.ledger import facts_from_tool_calls
from app.modules.ai.agents.clinic.llm import ModelClient, ModelNotConfigured
from app.modules.ai.agents.clinic.assistant import prompts as assistant_prompts
from app.modules.ai.agents.clinic.assistant import tools as assistant_tools
from app.modules.ai.agents.clinic.assistant.tools import StaffContext

logger = logging.getLogger(__name__)

#: Tool rounds per turn (DESIGN.md §3.3).
MAX_TOOL_ROUNDS = 6
#: Turn deadline, seconds (same as the patient agent).
TURN_TIMEOUT_SECONDS = 45.0


@dataclass
class AssistantRunResult:
    """What one assistant turn produced."""

    content: str | None
    tool_calls_made: list[dict] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    #: None | "model_error" | "grounding_failed". "medical_refusal" and
    #: "no_llm" are decided by the endpoint, before the runner runs.
    blocked_reason: str | None = None


class AssistantRunner:
    """Tool-loop runner over an injected ``ModelClient``."""

    def __init__(
        self,
        client: ModelClient,
        *,
        max_iterations: int = MAX_TOOL_ROUNDS,
        timeout_seconds: float = TURN_TIMEOUT_SECONDS,
    ):
        self.client = client
        self.max_iterations = max_iterations
        self.timeout_seconds = timeout_seconds

    async def run(
        self,
        ctx: StaffContext,
        *,
        user_message: str,
        history: list[dict] | None = None,
    ) -> AssistantRunResult:
        started = time.monotonic()
        messages: list[dict] = [
            {"role": "system", "content": assistant_prompts.assistant_system_prompt(ctx.clinic)}
        ]
        for item in history or []:
            if item.get("role") in ("user", "assistant") and item.get("content"):
                messages.append({"role": item["role"], "content": item["content"]})
        messages.append({"role": "user", "content": user_message})

        def _remaining_timeout() -> float:
            return max(0.0, self.timeout_seconds - (time.monotonic() - started))

        tool_calls_made: list[dict] = []
        tokens_in = 0
        tokens_out = 0
        draft: str | None = None
        tool_cache: dict[str, dict] = {}

        def _cache_key(name: str, arguments: dict) -> str:
            return json.dumps(
                {"name": name, "arguments": arguments},
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )

        try:
            for _round in range(self.max_iterations):
                if _remaining_timeout() <= 0:
                    logger.info("assistant.runner_deadline")
                    break
                response = await self.client.complete(
                    messages,
                    tools=assistant_tools.tool_schemas(),
                    timeout=_remaining_timeout(),
                )
                tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
                tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
                if not response.tool_calls:
                    draft = response.content
                    break
                assistant_message: dict = {
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": [],
                }
                tool_messages = []
                for call in response.tool_calls:
                    key = _cache_key(call.name, call.arguments)
                    if key in tool_cache:
                        outcome = tool_cache[key]
                    else:
                        outcome = await assistant_tools.dispatch(
                            ctx, call.name, call.arguments
                        )
                        tool_cache[key] = outcome
                    record = {"name": call.name, "status": outcome["status"]}
                    if outcome["status"] == "ok":
                        record["result"] = outcome["result"]
                    else:
                        record["error"] = outcome.get("error")
                    tool_calls_made.append(record)
                    assistant_message["tool_calls"].append(
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(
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
                messages.append(assistant_message)
                messages.extend(tool_messages)
            else:
                # Ran out of rounds without a final message: ask for one,
                # if the budget allows.
                if _remaining_timeout() > 0:
                    response = await self.client.complete(
                        messages, tools=None, timeout=_remaining_timeout()
                    )
                    tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
                    tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
                    draft = response.content

            if not draft and _remaining_timeout() > 0:
                # The model said nothing — re-ask once instead of a
                # silent turn.
                messages.append(
                    {
                        "role": "user",
                        "content": "رد بجملة قصيرة — لا تترك الرسالة من غير رد.",
                    }
                )
                response = await self.client.complete(
                    messages, tools=None, timeout=_remaining_timeout()
                )
                tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
                tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
                draft = response.content

            if draft:
                facts = facts_from_tool_calls(tool_calls_made)
                staff_messages = [user_message] + [
                    item.get("content") or ""
                    for item in (history or [])
                    if item.get("role") == "user" and item.get("content")
                ]
                if facts:
                    reason = check_grounding(draft, facts, staff_messages)
                else:
                    reason = check_unsourced_numerals(draft, user_message)
                if reason is not None and _remaining_timeout() > 0:
                    logger.info("assistant.grounding_regen reason=%s", reason)
                    messages.append({"role": "user", "content": CORRECTION_INSTRUCTION})
                    regen = await self.client.complete(
                        messages, tools=None, timeout=_remaining_timeout()
                    )
                    tokens_in += int((regen.usage or {}).get("prompt_tokens") or 0)
                    tokens_out += int((regen.usage or {}).get("completion_tokens") or 0)
                    draft = regen.content or draft
                    # Re-check the regenerated draft: a second failure
                    # withholds the reply instead of showing a wrong figure.
                    facts = facts_from_tool_calls(tool_calls_made)
                    if facts:
                        reason = check_grounding(draft, facts, staff_messages)
                    else:
                        reason = check_unsourced_numerals(draft, user_message)
                    if reason is not None:
                        logger.info("assistant.grounding_failed reason=%s", reason)
                        return AssistantRunResult(
                            content=None,
                            tool_calls_made=tool_calls_made,
                            tokens_in=tokens_in,
                            tokens_out=tokens_out,
                            blocked_reason="grounding_failed",
                        )
        except ModelNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001 — a model failure is a blocked turn, not a 500
            logger.warning("assistant.model_error error=%s", type(exc).__name__)
            return AssistantRunResult(
                content=None,
                tool_calls_made=tool_calls_made,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                blocked_reason="model_error",
            )

        if not draft:
            return AssistantRunResult(
                content=None,
                tool_calls_made=tool_calls_made,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                blocked_reason="model_error",
            )
        return AssistantRunResult(
            content=draft,
            tool_calls_made=tool_calls_made,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            blocked_reason=None,
        )


def _tool_result_text(outcome: dict) -> str:
    """Serialize a tool outcome for the model (errors stay visible, not fatal)."""
    if outcome.get("status") == "ok":
        return json.dumps(outcome.get("result"), ensure_ascii=False, default=str)
    return json.dumps({"error": outcome.get("error")}, ensure_ascii=False)
