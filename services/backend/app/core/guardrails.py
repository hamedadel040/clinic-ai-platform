"""AI guardrails — local shim of the platform's ``app.core.guardrails``.

The copied inbox service checks AI-authored outbound messages at the
insert boundary (``service.py`` §173): ``default_guardrail().evaluate``
must return a verdict with ``decision`` / ``reason`` / ``checks``.

STUB: this assembly's guardrail always allows. The real content safety
for the clinic agent is the grounding check in the agent turn
(``app/modules/ai/agents/clinic/turn.py``), which withholds ungrounded
replies. A production deployment must plug the platform's guardrail
(content, PII-leakage and injection-echo checks) back in here.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Sender types the guardrail boundary applies to (inbox ``service.py``).
AI_SENDER_TYPES = frozenset({"ai"})


@dataclass
class GuardrailVerdict:
    decision: str = "allow"
    reason: str = ""
    checks: list = field(default_factory=list)


class _AllowAllGuardrail:
    """Stub guardrail — allows everything (see module docstring)."""

    def evaluate(self, body: str, context: dict) -> GuardrailVerdict:
        return GuardrailVerdict(decision="allow", reason="", checks=[])


def default_guardrail() -> _AllowAllGuardrail:
    return _AllowAllGuardrail()
