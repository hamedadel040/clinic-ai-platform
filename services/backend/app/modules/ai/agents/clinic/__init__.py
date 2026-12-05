"""Clinic agent — the clinic AI receptionist (kind ``clinic``).

New kind, ported from the store customer agent's *discipline* (two-part
prompt, grounding ledger, closed tool vocabulary, state machine,
handover, turn deadline), NOT a copy of the ``customer`` kind. The
vision matching pipeline is dropped entirely; only the image
classifier gate remains (see ``image_gate.py``).
"""

from app.modules.ai.agents.clinic.definition import DEFINITION, get_definition
from app.modules.ai.agents.clinic.turn import TurnInput, TurnOutcome, run_clinic_turn

__all__ = ["DEFINITION", "TurnInput", "TurnOutcome", "get_definition", "run_clinic_turn"]
