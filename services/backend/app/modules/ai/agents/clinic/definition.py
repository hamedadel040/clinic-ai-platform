"""Agent Definition — Clinic.

Registers the ``clinic`` kind with this assembly's local registry. This
is a NEW kind — not an edit of the store ``customer`` kind — so store
behavior can never regress (AGENT-CLINIC-PLAN.md §9 Q7).

The clinic agent differs from the store agent in exactly one respect:
booking is a mutation the clinic agent is allowed to perform (create /
cancel / reschedule an appointment) — that is the product. Everything
else keeps the store agent's read-only discipline, and the only other
non-read tool is ``handover_to_human``.

The booking mutation itself is split by report §10 items 3–4: the
model only PROPOSES (``propose_booking`` / ``propose_cancellation`` /
``propose_reschedule`` — drafts, no slot consumed); the commit runs in
code (``booking_flow.commit_draft``) after the patient confirms.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.modules.ai.agents.clinic.prompts import CLINIC_BASE_SYSTEM_PROMPT

#: The clinic tool vocabulary (closed — the model may call nothing else).
#: Report §10 items 3–4: the model PROPOSES booking changes; the commit
#: functions (book/cancel/reschedule) are code-only and never appear
#: here, in the registry, or in the model's tool list.
CLINIC_TOOLS = [
    "search_services",
    "get_service_details",
    "get_service_photos",
    "get_clinic_info",
    "get_my_appointments",
    "find_clinic_playbook",
    "get_free_slots",
    "propose_booking",
    "propose_cancellation",
    "propose_reschedule",
    "submit_booking_request",
    "join_waitlist",
    "handover_to_human",
]

#: Handover reasons. ``medical`` is any diagnosis / prescription /
#: dosage / "what should I take" question; ``emergency`` is red-flag
#: wording (report §10 item 1) — it gates even with booking words.
HANDOVER_REASONS = frozenset(
    {"complex_problem", "missing_data", "customer_request", "complaint", "medical", "emergency"}
)


@dataclass(frozen=True)
class AgentCapability:
    name: str
    description: str
    required: bool = False


@dataclass
class ClinicAgentDefinition:
    kind: str = "clinic"
    name: str = "Clinic Reception Agent"
    description: str = (
        "Greets patients, answers questions about services / doctors / "
        "prices / working hours from trusted clinic data, shows free slots, "
        "and books / cancels / reschedules appointments. Hands over to a "
        "human for medical questions and unsolved problems. Never diagnoses."
    )
    capabilities: list[AgentCapability] = field(
        default_factory=lambda: [
            AgentCapability("search_services", "Search services with price and duration", True),
            AgentCapability("get_service_details", "One service: description, duration, price, doctors", True),
            AgentCapability("get_service_photos", "Clinic/service photos (optional)", False),
            AgentCapability("get_clinic_info", "Clinic facts: hours, branches, doctors, prices, policies", True),
            AgentCapability("get_my_appointments", "The patient's appointments by phone", True),
            AgentCapability("find_clinic_playbook", "The clinic's written steps for a recurring problem", False),
            AgentCapability("get_free_slots", "Free appointment slots for a day / next days", True),
            AgentCapability("propose_booking", "Propose a booking (draft — patient confirms, code commits)", True),
            AgentCapability("propose_cancellation", "Propose cancelling the patient's appointment (draft)", True),
            AgentCapability("propose_reschedule", "Propose moving the appointment to a free slot (draft)", True),
            AgentCapability("submit_booking_request", "Record a booking request (no live slots)", False),
            AgentCapability("join_waitlist", "Register the patient on the waitlist", False),
            AgentCapability("handover_to_human", "Escalate the conversation to human staff", True),
        ]
    )
    system_prompt_template: str = CLINIC_BASE_SYSTEM_PROMPT
    default_model: str = "fast"
    enforce_grounding: bool = True
    default_tools: list[str] = field(default_factory=lambda: list(CLINIC_TOOLS))
    allowed_tools: list[str] = field(default_factory=lambda: list(CLINIC_TOOLS))
    task_types: list[str] = field(
        default_factory=lambda: ["patient_inquiry", "service_search", "booking", "voice_turn"]
    )
    guardrail_profile: str = "clinic"
    provisioning_policy: dict = field(
        default_factory=lambda: {
            "is_canonical": True,
            "auto_provision": True,
            "singleton_per_tenant": True,
        }
    )


DEFINITION = ClinicAgentDefinition()

#: Local registry (this assembly has no platform AgentRegistry yet).
_REGISTRY: dict[str, ClinicAgentDefinition] = {DEFINITION.kind: DEFINITION}


def get_definition(kind: str = "clinic") -> ClinicAgentDefinition | None:
    """Return the registered definition for ``kind``."""
    return _REGISTRY.get(kind)
