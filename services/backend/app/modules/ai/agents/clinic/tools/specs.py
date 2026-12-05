"""Clinic tool registry — the closed tool vocabulary.

Each tool is a ``ToolSpec``: JSON schema (generated from the tool's
pydantic Args model, ``additionalProperties: false`` included) plus the
async handler. ``dispatch`` validates arguments strictly, runs the
handler with the server-bound ``ToolContext``, and normalizes the
outcome to ``{"status": "ok", "result": ...}`` /
``{"status": "error", "error": ...}`` — the shape the fact ledger reads
(only ``ok`` results contribute facts).

Risk rating (report §10 item 8), enforced in code:

* ``low`` — read-only: service lookup, clinic info, my
  appointments, playbook, free slots. No side effects.
* ``medium`` — a write the patient explicitly asked for, or a state
  change that is reversible: proposing a booking change (creates a
  draft, no slot consumed), a booking request, a waitlist join, a
  handover. The model may call these.
* ``high`` — a slot-consuming write: committing a booking, cancelling
  one, rescheduling one. **The model may never call these.** They live
  in ``appointments.py`` as plain functions and run only from
  ``booking_flow.commit_draft`` — after a patient confirmation, in
  code. They are not in this registry at all, so ``dispatch`` refuses
  them and ``tool_schemas`` never shows them to the model.

``search_knowledge`` stays retired (merged into ``get_clinic_info``'s
optional ``question``), as in the store agent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from pydantic import ValidationError as PydanticValidationError

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.tools import appointments, clinic_info, handover, playbook, services
from app.modules.ai.agents.clinic.tools._shared import ToolContext

#: Risk rating of a tool. ``high`` tools are never model-callable.
ToolRisk = Literal["low", "medium", "high"]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[dict]]
    risk: ToolRisk = "low"
    #: Whether the model may call this tool. False = code-only.
    model_callable: bool = True


def _strip_titles(schema: dict) -> dict:
    """Drop pydantic's per-field ``title`` keys from a tool schema.

    The model never needs them — it reads the field NAME and the
    description — and they are pure prompt bloat: 45 titles, ~1,130
    chars (~320 tokens) per call, resent on every round. Measured
    2026-12-05: tool schemas 9,014 chars -> 7,884 chars (-12.5%),
    whole prompt ~4,467 -> ~4,144 tokens.
    """
    out: dict = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if isinstance(value, dict):
            out[key] = _strip_titles(value)
        elif isinstance(value, list):
            out[key] = [
                _strip_titles(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            out[key] = value
    return out


def _spec(
    name: str,
    description: str,
    args_model,
    handler,
    *,
    risk: ToolRisk = "low",
    model_callable: bool = True,
) -> ToolSpec:
    schema = _strip_titles(args_model.model_json_schema())
    schema["additionalProperties"] = False
    return ToolSpec(
        name=name,
        description=description,
        parameters=schema,
        handler=handler,
        risk=risk,
        model_callable=model_callable,
    )


TOOLS: dict[str, ToolSpec] = {}


def _register(spec: ToolSpec) -> None:
    TOOLS[spec.name] = spec


# 8 tools (P1-6 consolidation, 13 -> 8). The old handlers still exist
# as internal functions (``_search_services`` etc.) for the prefetch
# and unit tests, but the MODEL only ever sees these eight — the three
# confusion pairs (which propose_*, which price path, request vs
# waitlist) no longer exist as decisions for it to get wrong.
_register(
    _spec(
        "lookup_service",
        "The ONE service tool: search clinic services by name or symptom words (query), OR fetch one service by service_id for full details (description, duration, price, doctors, prep/aftercare, photo keys). Use this for ANY service, price or doctor question — NOT get_clinic_info.",
        services.LookupServiceArgs,
        services._lookup_service,
        risk="low",
    )
)
_register(
    _spec(
        "get_clinic_info",
        "Published facts about the clinic itself — hours, location, booking, cancellation, deposit, insurance, preparation — by exact topic, or all. NOT services, prices or doctors: those are lookup_service.",
        clinic_info.GetClinicInfoArgs,
        clinic_info._get_clinic_info,
        risk="low",
    )
)
_register(
    _spec(
        "get_my_appointments",
        "The patient's upcoming and past appointments, by the phone bound to this conversation.",
        appointments.GetMyAppointmentsArgs,
        appointments._get_my_appointments,
        risk="low",
    )
)
_register(
    _spec(
        "find_clinic_playbook",
        "How to handle a recurring patient PROBLEM or situation (written steps: what to bring, prep, appointment confusion) — NOT facts about the clinic (those are get_clinic_info) and NOT medical questions (those hand over).",
        playbook.FindClinicPlaybookArgs,
        playbook._find_clinic_playbook,
        risk="low",
    )
)
_register(
    _spec(
        "get_free_slots",
        "Free appointment slots for a day, or the next days with slots. Duration comes from the service. Set booking_intent=true only when the patient is actually booking.",
        appointments.GetFreeSlotsArgs,
        appointments._get_free_slots,
        risk="low",
    )
)
_register(
    _spec(
        "propose_change",
        "Propose ONE booking change (draft only — the patient must confirm, then the system commits it). kind=book proposes a booking for a free slot; kind=cancel proposes cancelling the patient's appointment; kind=reschedule proposes moving it to a new free slot (starts_at is the NEW slot). This does NOT book, cancel or move anything itself.",
        appointments.ProposeChangeArgs,
        appointments._propose_change,
        risk="medium",
    )
)
_register(
    _spec(
        "join_waitlist",
        "Record interest when there is no live slot: reason=no_slots joins the waitlist for a service/doctor; reason=request records a booking request the team confirms. Neither is a confirmed appointment.",
        appointments.JoinWaitlistArgsV2,
        appointments._join_waitlist_v2,
        risk="medium",
    )
)
_register(
    _spec(
        "handover_to_human",
        "Escalate the conversation to human staff. Reasons: complex_problem, missing_data, customer_request, complaint, medical, emergency.",
        handover.HandoverToHumanArgs,
        handover._handover_to_human,
        risk="medium",
    )
)


def tool_schemas() -> list[dict]:
    """JSON schemas for the model client — model-callable tools only.

    Code-only tools (``model_callable=False``) never reach the model,
    so the model cannot even ask for them.
    """
    return [
        {"type": "function", "function": {"name": spec.name, "description": spec.description, "parameters": spec.parameters}}
        for spec in TOOLS.values()
        if spec.model_callable
    ]


async def dispatch(ctx: ToolContext, name: str, arguments: dict) -> dict:
    """Validate and run one tool call; normalize to {status, result|error}.

    Refuses unknown tools AND tools that are not model-callable (the
    commit functions are not in this registry at all, so a model that
    invents ``book_appointment`` gets an error, never a booking).
    """
    spec = TOOLS.get(name)
    if spec is None:
        return {"status": "error", "error": f"unknown tool: {name}"}
    if not spec.model_callable:
        return {"status": "error", "error": f"tool not available to the model: {name}"}
    # Handover args are a plain BaseModel (extras dropped by design); the
    # rest are strict. Both validate through their Args model.
    args_model = {
        "lookup_service": services.LookupServiceArgs,
        "get_clinic_info": clinic_info.GetClinicInfoArgs,
        "get_my_appointments": appointments.GetMyAppointmentsArgs,
        "find_clinic_playbook": playbook.FindClinicPlaybookArgs,
        "get_free_slots": appointments.GetFreeSlotsArgs,
        "propose_change": appointments.ProposeChangeArgs,
        "join_waitlist": appointments.JoinWaitlistArgsV2,
        "handover_to_human": handover.HandoverToHumanArgs,
    }[name]
    try:
        args = args_model.model_validate(arguments or {})
    except PydanticValidationError as exc:
        return {"status": "error", "error": f"invalid arguments for {name}: {exc.errors()}"}
    try:
        result = await spec.handler(ctx, **args.model_dump())
        return {"status": "ok", "result": result}
    except DomainError as exc:
        return {"status": "error", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — a tool failure must not fail the turn
        return {"status": "error", "error": f"{name} failed: {exc}"}
