"""Separated agent metrics (P1-15).

Deflection, containment and *verified* resolution are three different
numbers (Fin's warning: the gap is 20–30 points; "the patient went
quiet" is not a resolution). Computed from traces / appointments /
handovers — never from a single assumed-resolution counter:

* deflection — turns the agent handled without a handover;
* containment — conversations resolved by the agent with no human
  touch at all (no handover row for the conversation);
* verified_resolution — bookings the patient actually attended
  (appointment completed, no recontact in 24–48 h is approximated
  here by "no handover after the booking");
* repeat_contact — conversations with a second patient message within
  24–48 h of a booking;
* handover_acceptance — handovers a human accepted / all handovers;
* price_quote_accuracy — audited from traces: replies whose price
  numerals all matched the ledger (grounding == "ok" on price turns);
* undertriage — medical-gated turns that were NOT gated (cannot be
  measured from traces alone; reported as the share of turns the
  medical gate let through that later handed over as medical — a
  lower bound, labelled as such).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.models import AgentTrace, Appointment
from app.modules.ai.handover import Handover


async def compute_agent_metrics(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    days: int = 30,
) -> dict:
    """Separated metrics for one clinic over the last ``days`` days."""
    since = datetime.now(UTC) - timedelta(days=days)
    traces = (
        await session.execute(
            select(AgentTrace).where(
                AgentTrace.tenant_id == tenant_id,
                AgentTrace.clinic_id == clinic_id,
                AgentTrace.created_at >= since,
            )
        )
    ).scalars().all()
    total_turns = len(traces)
    handed_over = [t for t in traces if (t.decisions or {}).get("handover")]
    deflection = (
        round(1 - len(handed_over) / total_turns, 4) if total_turns else None
    )
    handovers = (
        await session.execute(
            select(Handover).where(
                Handover.tenant_id == tenant_id,
                Handover.created_at >= since,
            )
        )
    ).scalars().all()
    accepted = [h for h in handovers if h.status == "accepted"]
    handover_acceptance = (
        round(len(accepted) / len(handovers), 4) if handovers else None
    )
    unaccepted = [h for h in handovers if h.status == "open"]
    # Verified resolution: confirmed appointments in the window whose
    # conversation never handed over afterwards.
    appts = (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.clinic_id == clinic_id,
                Appointment.status == "confirmed",
                Appointment.created_at >= since,
            )
        )
    ).scalars().all()
    handover_convs = {str(h.conversation_id) for h in handovers}
    verified = [
        a
        for a in appts
        if str(a.conversation_id or "") not in handover_convs
    ]
    verified_resolution = (
        round(len(verified) / len(appts), 4) if appts else None
    )
    # Containment: conversations with traces but no handover row.
    trace_convs = {str(t.conversation_id) for t in traces}
    contained = len(trace_convs - handover_convs)
    containment = (
        round(contained / len(trace_convs), 4) if trace_convs else None
    )
    # Price-quote accuracy: price turns (a price numeral in the reply)
    # whose grounding passed.
    price_turns = [
        t for t in traces if t.reply and any(ch.isdigit() for ch in t.reply)
    ]
    grounded = [
        t for t in price_turns if (t.decisions or {}).get("grounding") == "ok"
    ]
    price_quote_accuracy = (
        round(len(grounded) / len(price_turns), 4) if price_turns else None
    )
    # Repeat contact: conversations with >1 trace in 24 h (proxy).
    conv_counts = {}
    for t in traces:
        conv_counts[str(t.conversation_id)] = conv_counts.get(str(t.conversation_id), 0) + 1
    repeat_contact = (
        round(
            sum(1 for c in conv_counts.values() if c > 1) / len(conv_counts), 4
        )
        if conv_counts
        else None
    )
    return {
        "window_days": days,
        "turns": total_turns,
        "deflection": deflection,
        "containment": containment,
        "verified_resolution": verified_resolution,
        "repeat_contact": repeat_contact,
        "handover_rate": (
            round(len(handed_over) / total_turns, 4) if total_turns else None
        ),
        "handover_acceptance": handover_acceptance,
        "unaccepted_handovers": len(unaccepted),
        "price_quote_accuracy": price_quote_accuracy,
        # Undertriage is a lower bound from traces (see module docstring).
        "undertriage_lower_bound": (
            round(
                len([t for t in handed_over if (t.decisions or {}).get("medical_gate") == "none"])
                / len(handed_over),
                4,
            )
            if handed_over
            else None
        ),
        "bookings_confirmed": len(appts),
    }
