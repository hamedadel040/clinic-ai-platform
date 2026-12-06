"""Shadow-mode pre-launch validation (P2-7).

In shadow mode the agent drafts replies on real clinic traffic but a
human sends — the draft is scored on factual correctness, retrieval
and hallucination, using the trace viewer as the tooling. Scores are
computed from a stored trace + the human's sent reply:

* factual_correctness — every numeral in the draft traces to a tool
  fact (the numeric gate, re-run on the trace);
* retrieval — the draft's tool calls covered the question (at least
  one successful read tool when the draft states a fact);
* hallucination — 1.0 when no ungrounded numeral/claim, 0.0 when the
  gate fails;
* human_agreement — 1.0 when the human sent the draft as-is, 0.5
  when edited, 0.0 when replaced (passed in by the caller).
"""

from __future__ import annotations

from app.modules.ai.agents.clinic.grounding import check_numeric_gate


def score_shadow_trace(
    trace: dict, *, human_sent: str | None = None, human_edited: bool = False
) -> dict:
    """Score one shadow turn from its trace dict."""
    draft = trace.get("reply") or ""
    tool_calls = trace.get("tool_calls") or []
    decisions = trace.get("decisions") or {}
    gate_reason = check_numeric_gate(draft, tool_calls, []) if draft else "empty"
    hallucination_free = 1.0 if gate_reason is None else 0.0
    read_tools = [
        c for c in tool_calls if c.get("status") == "ok" and c.get("name") in (
            "lookup_service", "get_clinic_info", "get_my_appointments",
            "find_clinic_playbook", "get_free_slots",
        )
    ]
    retrieval = 1.0 if (not draft or read_tools or decisions.get("grounding") == "verified_readback") else 0.0
    if human_sent is None:
        agreement = None
    elif human_sent.strip() == draft.strip():
        agreement = 1.0
    elif human_edited:
        agreement = 0.5
    else:
        agreement = 0.0
    factual = hallucination_free
    scores = [s for s in (factual, retrieval, hallucination_free) if s is not None]
    return {
        "factual_correctness": factual,
        "retrieval": retrieval,
        "hallucination_free": hallucination_free,
        "human_agreement": agreement,
        "overall": round(sum(scores) / len(scores), 4) if scores else None,
        "gate_reason": gate_reason,
    }
