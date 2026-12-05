"""Clinic Assistant — the staff-facing AI assistant (DESIGN.md).

SEPARATE from the patient agent (Noor, the WhatsApp receptionist):
this assistant answers the clinic's own staff from the clinic's own
records (services/prices, doctors/hours, appointments, patients,
inbox, reports). V1 is READ-ONLY — it answers questions, it does not
book, cancel, reschedule, send messages, or change settings. It is
stateless per turn: history is client-held, no assistant chat rows are
persisted (audit trail is ``LlmUsage`` rows with ``purpose="assistant"``).
"""

from app.modules.ai.agents.clinic.assistant.medical import classify_staff_medical
from app.modules.ai.agents.clinic.assistant.runner import (
    AssistantRunner,
    AssistantRunResult,
)
from app.modules.ai.agents.clinic.assistant.tools import StaffContext, dispatch, tool_schemas

__all__ = [
    "AssistantRunner",
    "AssistantRunResult",
    "StaffContext",
    "classify_staff_medical",
    "dispatch",
    "tool_schemas",
]
