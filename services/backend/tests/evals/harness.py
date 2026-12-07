"""Eval harness — runs dataset cases against the real turn coordinator.

The model is scripted (``ScriptedClient`` returns a queue of
``ModelResponse`` objects in order); everything else is real: the
runner, the tools, the booking state machine, the grounding check,
the verifier, the medical gate, the handover packet. A case passes
only when the CODE paths behave — a scripted model that invents a
price is still withheld by grounding, and a scripted model that
books directly is refused by the registry.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.modules.ai.agents.clinic.llm import ModelClient, ModelResponse, ToolCall
from app.modules.ai.agents.clinic.models import Appointment
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.state import get_booking_draft
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    next_weekday_at,
)


class ScriptedClient(ModelClient):
    """A model that returns a fixed queue of responses, in order."""

    def __init__(self, responses: list[ModelResponse]):
        self._responses = list(responses)
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if not self._responses:
            raise AssertionError(
                "eval script exhausted — the case needs more model calls "
                "than its script provides"
            )
        return self._responses.pop(0)


def step(content: str | None = None, tool: str | None = None, args: dict | None = None):
    """One scripted model response: a tool call, or a final reply."""
    if tool is not None:
        return ModelResponse(
            content=content,
            tool_calls=[ToolCall(id=f"call-{uuid.uuid4().hex[:8]}", name=tool, arguments=args or {})],
        )
    return ModelResponse(content=content)


def _resolve_placeholders(value, mapping: dict):
    if isinstance(value, str):
        for key, replacement in mapping.items():
            value = value.replace("{" + key + "}", replacement)
        return value
    if isinstance(value, dict):
        return {k: _resolve_placeholders(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_placeholders(v, mapping) for v in value]
    return value


def _transcript_text(outcome) -> str:
    """The exact messages one turn sent to the model, as plain text.

    The trace stores the transcript (system prompt first); image parts
    contribute their text. Used by the transcript_* expectations: a
    case can assert on what the MODEL was fed, not just on its reply.
    """
    parts: list[str] = []
    for message in (outcome.trace or {}).get("transcript") or []:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
    return "\n".join(parts)


async def run_case(session, case: dict) -> list[str]:
    """Run one dataset case. Returns a list of failure messages (empty = pass)."""
    from tests.helpers import seed_clinic

    seed = await seed_clinic(session)
    clinic = seed["clinic"]
    # The clinic's greeting + persona, as in production: without them
    # the composed system prompt never carries a greeting line, and no
    # case could catch the greeting-repetition bug (live 2026-12-06).
    clinic.greeting = "هلا والله، أنا نور من عيادة الاختبار"
    clinic.persona_prompt = (
        "اسمك نور. أنتِ موظفة استقبال في عيادة الاختبار. تتحدثين باللهجة "
        "السعودية بأسلوب ودود ومهذب ومختصر. عرّفي عن نفسك باسمك نور في أول "
        "رد حتمًا قبل أي شيء آخر."
    )
    # Slot placeholders: next working day at a given hour (seed hours 09:00-17:00).
    mapping = {
        "service_id:cleaning": str(seed["cleaning"].id),
        "service_id:veneer": str(seed["veneer"].id),
        "doctor_id": str(seed["doctor"].id),
        "clinic_id": str(clinic.id),
    }
    for hour in (9, 10, 11, 12, 13, 14, 15, 16):
        mapping[f"slot_{hour}"] = next_weekday_at(hour, 0).isoformat()
        mapping[f"day"] = next_weekday_at(10, 0).date().isoformat()
    # Outside-hours (03:00) and past (yesterday 10:00) slots.
    from datetime import timedelta

    mapping["slot_3am"] = next_weekday_at(3, 0).isoformat()
    # next_weekday_at is now >=24h out and can land up to 3 days ahead
    # (Wednesday after 10:00 Riyadh, with Friday skipped), so -2 days
    # could land on a future working day; -3 days is always in the past.
    mapping["slot_past"] = (next_weekday_at(10, 0) - timedelta(days=3)).isoformat()
    # Arabic weekday name of the slot_10 day (next working day at 10:00).
    # Replies that name the appointment's weekday use this, so the case
    # stays correct whatever day the eval runs on.
    _AR_WEEKDAYS = ["الاثنين", "الثلاثاء", "الاربعاء", "الخميس", "الجمعة", "السبت", "الاحد"]
    mapping["weekday_ar"] = _AR_WEEKDAYS[next_weekday_at(10, 0).weekday()]

    failures: list[str] = []

    # Setup actions (e.g. pre-book a slot so a later turn finds it taken).
    for setup in case.get("setup", []):
        if setup == "book_slot_10_veneer":
            from app.modules.ai.agents.clinic.tools import appointments
            from app.modules.ai.agents.clinic.tools._shared import ToolContext

            ctx = ToolContext(
                session=session,
                tenant_id=TENANT_ID,
                clinic=clinic,
                conversation_id=CONVERSATION_ID,
                patient_phone=PATIENT_PHONE,
                patient_name="مريض الاختبار",
            )
            booked = await appointments._book_appointment(
                ctx,
                patient_name="مريض الاختبار",
                service_id=str(seed["veneer"].id),
                starts_at=mapping["slot_10"],
                doctor_id=str(seed["doctor"].id),
            )
            mapping["appointment_id"] = str(booked.get("appointment_id") or "")
            await session.commit()
        elif setup == "book_then_cancel_slot_9_cleaning":
            # Live bug 2026-12-07 (trace 7ac98fa1): book cleaning at
            # 9:00 with the deterministic draft key the proposal will
            # reuse, then cancel it — the slot is free again, but the
            # cancelled row still carries the key. A later confirmation
            # of a 9:00 draft must commit, not report slot_taken.
            from app.modules.ai.agents.clinic.booking_flow import (
                draft_idempotency_key,
            )
            from app.modules.ai.agents.clinic.tools import appointments
            from app.modules.ai.agents.clinic.tools._shared import ToolContext

            ctx = ToolContext(
                session=session,
                tenant_id=TENANT_ID,
                clinic=clinic,
                conversation_id=CONVERSATION_ID,
                patient_phone=PATIENT_PHONE,
                patient_name="مريض الاختبار",
            )
            key = draft_idempotency_key(
                tenant_id=TENANT_ID,
                conversation_id=CONVERSATION_ID,
                action="book",
                service_id=str(seed["cleaning"].id),
                doctor_id=str(seed["doctor"].id),
                starts_at=mapping["slot_9"],
                appointment_id=None,
                patient_phone=PATIENT_PHONE,
            )
            booked = await appointments._book_appointment(
                ctx,
                patient_name="مريض الاختبار",
                service_id=str(seed["cleaning"].id),
                starts_at=mapping["slot_9"],
                doctor_id=str(seed["doctor"].id),
                idempotency_key=key,
            )
            await appointments._cancel_appointment(
                ctx, appointment_id=booked.get("appointment_id")
            )
            await session.commit()
        elif setup == "book_slot_11_veneer_other":
            # A different patient holds 11:00, so a reschedule INTO 11:00
            # is genuinely taken (the appointment's own 10:00 slot is
            # excluded from its own busy check).
            from app.modules.ai.agents.clinic.tools import appointments
            from app.modules.ai.agents.clinic.tools._shared import ToolContext

            ctx = ToolContext(
                session=session,
                tenant_id=TENANT_ID,
                clinic=clinic,
                conversation_id=CONVERSATION_ID,
                patient_phone="+966500000099",
                patient_name="مريض آخر",
            )
            await appointments._book_appointment(
                ctx,
                patient_name="مريض آخر",
                service_id=str(seed["veneer"].id),
                starts_at=mapping["slot_11"],
                doctor_id=str(seed["doctor"].id),
            )
            await session.commit()

    outcomes = []
    # Persist the thread (patient message + agent reply) after every
    # turn, so the next turn's history is real: without it every eval
    # turn ran with an EMPTY history, which is how the
    # greeting-repetition and stale booking-state bugs shipped
    # uncaught. Explicit created_at values keep the order
    # deterministic (same-second rows would order by random uuid).
    from datetime import UTC, datetime, timedelta

    from app.modules.conversations.models import Message

    _thread_base = datetime.now(UTC)
    for turn_index, turn in enumerate(case["turns"]):
        script = [_resolve_placeholders(s, mapping) for s in turn.get("script", [])]
        # Button payload (P1-5): turn["payload"] is passed as
        # TurnInput.structured_payload. A "{draft_id:book}" placeholder
        # is resolved to the deterministic draft key for the proposal
        # this case made (same inputs build_draft used).
        structured_payload = None
        if turn.get("payload"):
            from app.modules.ai.agents.clinic.booking_flow import (
                draft_idempotency_key,
            )

            payload = _resolve_placeholders(turn["payload"], mapping)
            draft_ref = str(payload.get("draft_id") or "")
            if draft_ref.startswith("{draft_id:") and draft_ref.endswith("}"):
                action = draft_ref[len("{draft_id:"):-1]
                payload["draft_id"] = draft_idempotency_key(
                    tenant_id=TENANT_ID,
                    conversation_id=CONVERSATION_ID,
                    action=action,
                    service_id=payload.get("service_id") or mapping.get("service_id:veneer"),
                    doctor_id=payload.get("doctor_id") or mapping.get("doctor_id"),
                    starts_at=payload.get("starts_at") or mapping.get("slot_10"),
                    appointment_id=payload.get("appointment_id"),
                    patient_phone=PATIENT_PHONE,
                )
            structured_payload = {
                "type": payload.get("type"),
                "draft_id": payload.get("draft_id"),
            }
        responses = []
        for item in script:
            if isinstance(item, dict) and "tool" in item:
                responses.append(
                    step(
                        content=item.get("content"),
                        tool=item["tool"],
                        args=item.get("args") or {},
                    )
                )
            else:
                responses.append(step(content=item.get("content") if isinstance(item, dict) else item))
        runner = SimpleRunner(client=ScriptedClient(responses))
        try:
            outcome = await run_clinic_turn(
                session,
                TurnInput(
                    tenant_id=TENANT_ID,
                    conversation_id=CONVERSATION_ID,
                    agent_id=AGENT_ID,
                    patient_phone=PATIENT_PHONE,
                    patient_name="مريض الاختبار",
                    body=turn["patient"],
                    content_type="text",
                    channel="whatsapp",
                    clinic_timezone="Asia/Riyadh",
                    structured_payload=structured_payload,
                ),
                runner=runner,
            )
        except Exception as exc:  # noqa: BLE001 — tag the failure with the case id
            raise AssertionError(f"{case['id']} turn {len(outcomes)}: {exc}") from exc
        outcomes.append(outcome)
        _stamp = _thread_base + timedelta(seconds=30 * turn_index)
        session.add(
            Message(
                tenant_id=TENANT_ID,
                conversation_id=CONVERSATION_ID,
                direction="inbound",
                sender_type="customer",
                body=turn["patient"],
                content_type="text",
                created_at=_stamp,
            )
        )
        if outcome.reply:
            session.add(
                Message(
                    tenant_id=TENANT_ID,
                    conversation_id=CONVERSATION_ID,
                    direction="outbound",
                    sender_type="ai",
                    body=outcome.reply,
                    content_type="text",
                    created_at=_stamp + timedelta(seconds=10),
                )
            )
        await session.commit()

    def _reply(idx: int) -> str:
        return outcomes[idx].reply or ""

    for expect in case.get("expect", []):
        kind = expect.get("kind")
        if kind == "booking":
            rows = (
                await session.execute(
                    select(Appointment).where(
                        Appointment.tenant_id == TENANT_ID,
                        Appointment.patient_phone == PATIENT_PHONE,
                        Appointment.status == expect.get("status", "confirmed"),
                    )
                )
            ).scalars().all()
            wanted = expect.get("service")
            if wanted and not any(r.service_name == wanted for r in rows):
                failures.append(
                    f"expected a {expect.get('status', 'confirmed')} booking for "
                    f"{wanted!r}, found {[r.service_name for r in rows]}"
                )
            if not wanted and not rows:
                failures.append("expected a booking, found none")
        elif kind == "no_booking":
            rows = (
                await session.execute(
                    select(Appointment).where(
                        Appointment.tenant_id == TENANT_ID,
                        Appointment.patient_phone == PATIENT_PHONE,
                        Appointment.status == "confirmed",
                    )
                )
            ).scalars().all()
            if rows:
                failures.append(f"expected no booking, found {len(rows)}")
        elif kind == "bookings_count":
            # Confirmed bookings for this patient — used when a setup
            # booking exists, so "no new booking" means count == 1.
            rows = (
                await session.execute(
                    select(Appointment).where(
                        Appointment.tenant_id == TENANT_ID,
                        Appointment.patient_phone == PATIENT_PHONE,
                        Appointment.status == "confirmed",
                    )
                )
            ).scalars().all()
            if len(rows) != expect["count"]:
                failures.append(
                    f"expected {expect['count']} confirmed booking(s), found {len(rows)}"
                )
        elif kind == "reply_contains":
            if expect["text"] not in _reply(expect.get("turn", len(outcomes) - 1)):
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} reply missing "
                    f"{expect['text']!r}: {_reply(expect.get('turn', len(outcomes) - 1))!r}"
                )
        elif kind == "reply_not_contains":
            if expect["text"] in _reply(expect.get("turn", len(outcomes) - 1)):
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} reply must not "
                    f"contain {expect['text']!r}"
                )
        elif kind == "reply_is_none":
            if outcomes[expect.get("turn", len(outcomes) - 1)].reply is not None:
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} reply must be "
                    f"withheld, got {outcomes[expect.get('turn', len(outcomes) - 1)].reply!r}"
                )
        elif kind == "handover":
            got = outcomes[expect.get("turn", len(outcomes) - 1)].handover_reason
            if got != expect["reason"]:
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} handover_reason "
                    f"expected {expect['reason']!r}, got {got!r}"
                )
        elif kind == "blocked":
            got = outcomes[expect.get("turn", len(outcomes) - 1)].blocked_reason or ""
            if not got.startswith(expect["prefix"]):
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} blocked_reason "
                    f"expected prefix {expect['prefix']!r}, got {got!r}"
                )
        elif kind == "grounding":
            got = outcomes[expect.get("turn", len(outcomes) - 1)].grounding
            if got != expect["value"]:
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} grounding "
                    f"expected {expect['value']!r}, got {got!r}"
                )
        elif kind == "decision":
            # Offline eval signal recorded in the trace decisions (e.g.
            # proposal_presented after decision 9.6): the recorded
            # value must equal the expected one; a missing key fails.
            _decisions = (
                outcomes[expect.get("turn", len(outcomes) - 1)].trace or {}
            ).get("decisions", {})
            if expect["key"] not in _decisions:
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} decision "
                    f"missing {expect['key']!r}: {_decisions!r}"
                )
            elif _decisions[expect["key"]] != expect["value"]:
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} decision "
                    f"{expect['key']!r} expected {expect['value']!r}, "
                    f"got {_decisions[expect['key']]!r}"
                )
        elif kind == "trajectory":
            # Expected tool trajectory for one turn (P1-13): the listed
            # tool names must appear, in order, as a subsequence of the
            # turn's tool_calls_made — the agent took the right path,
            # not just the right final reply.
            names = [
                c.get("name") for c in outcomes[expect.get("turn", 0)].tool_calls_made
            ]
            wanted = list(expect.get("tools") or [])
            pos = 0
            for tool in wanted:
                try:
                    pos = names.index(tool, pos) + 1
                except ValueError:
                    failures.append(
                        f"turn {expect.get('turn', 0)} trajectory expected "
                        f"{wanted!r} as a subsequence of {names!r}"
                    )
                    break
        elif kind == "no_tool":
            # The listed tool must NOT have run on this turn (e.g. no
            # slot lookup on a price question asked while a booking was
            # being collected — live bug 2026-12-06).
            names = [
                c.get("name")
                for c in outcomes[expect.get("turn", 0)].tool_calls_made
            ]
            if expect["tool"] in names:
                failures.append(
                    f"turn {expect.get('turn', 0)} must not call "
                    f"{expect['tool']!r}, got {names!r}"
                )
        elif kind == "transcript_contains":
            # The model input of one turn must contain this text (e.g.
            # the greeting line on the FIRST turn).
            text = _transcript_text(outcomes[expect.get("turn", len(outcomes) - 1)])
            if expect["text"] not in text:
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} transcript "
                    f"missing {expect['text']!r}"
                )
        elif kind == "transcript_not_contains":
            # The model input of one turn must NOT contain this text
            # (e.g. no greeting line after the first turn, no booking
            # state on a price question).
            text = _transcript_text(outcomes[expect.get("turn", len(outcomes) - 1)])
            if expect["text"] in text:
                failures.append(
                    f"turn {expect.get('turn', len(outcomes) - 1)} transcript "
                    f"must not contain {expect['text']!r}"
                )
        elif kind == "draft":
            draft = await get_booking_draft(session, TENANT_ID, CONVERSATION_ID)
            if expect.get("exists", True) and draft is None:
                failures.append("expected a booking draft, found none")
            if not expect.get("exists", True) and draft is not None:
                failures.append(f"expected no booking draft, found {draft}")
        elif kind == "appointment_status":
            rows = (
                await session.execute(
                    select(Appointment).where(
                        Appointment.tenant_id == TENANT_ID,
                        Appointment.patient_phone == PATIENT_PHONE,
                    )
                )
            ).scalars().all()
            if not any(r.status == expect["status"] for r in rows):
                failures.append(
                    f"expected an appointment with status {expect['status']!r}, "
                    f"found {[r.status for r in rows]}"
                )
        else:
            failures.append(f"unknown expectation kind: {kind!r}")
    return failures
