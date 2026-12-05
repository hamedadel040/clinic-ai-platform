"""Eval harness — runs assistant dataset cases against the real runner.

The model is scripted (``ScriptedClient`` returns a queue of
``ModelResponse`` objects in order); everything else is real: the
runner, the four read-only tools, the grounding check, the medical
gate. A case passes only when the CODE paths behave — a scripted model
that invents a price is still withheld by grounding, and a scripted
model that asks for a booking gets an error from the registry.

The harness mirrors the endpoint's pre-runner medical gate
(``classify_staff_medical``: emergency/medical → ``medical_refusal``
with no model call; possibly_clinical proceeds), so the golden set
covers the refusal path too.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.modules.ai.agents.clinic.assistant.medical import classify_staff_medical
from app.modules.ai.agents.clinic.assistant.runner import AssistantRunner
from app.modules.ai.agents.clinic.assistant.tools import StaffContext
from app.modules.ai.agents.clinic.models import Appointment, Patient
from app.modules.conversations.models import Conversation, Message
from app.modules.customers.models import Customer
from tests.evals.harness import ScriptedClient, step
from tests.helpers import TENANT_ID, seed_clinic

RIYADH = ZoneInfo("Asia/Riyadh")


def _at_today(hour: int, *, day_offset: int = 0) -> datetime:
    """A clinic-local day/hour, stored as UTC (codebase convention)."""
    now = datetime.now(RIYADH) + timedelta(days=day_offset)
    local = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return local.astimezone(UTC)


async def _setup(session, clinic, setup: str) -> None:
    if setup == "patient_ahmed":
        session.add(Patient(
            tenant_id=TENANT_ID, clinic_id=clinic.id,
            phone="+966500000001", name="أحمد محمد", visits=2,
        ))
    elif setup == "appt_today_10_confirmed":
        session.add(Appointment(
            tenant_id=TENANT_ID, clinic_id=clinic.id,
            patient_phone="+966500000001", patient_name="أحمد محمد",
            doctor_name="د. سارة أحمد", service_name="تنظيف الأسنان",
            starts_at=_at_today(10), status="confirmed",
        ))
    elif setup == "appt_today_11_noshow":
        session.add(Appointment(
            tenant_id=TENANT_ID, clinic_id=clinic.id,
            patient_phone="+966500000002", patient_name="سارة علي",
            doctor_name="د. سارة أحمد", service_name="فينير الأسنان",
            starts_at=_at_today(11), status="no_show",
        ))
    elif setup == "appt_tomorrow_9":
        session.add(Appointment(
            tenant_id=TENANT_ID, clinic_id=clinic.id,
            patient_phone="+966500000001", patient_name="أحمد محمد",
            doctor_name="د. سارة أحمد", service_name="تنظيف الأسنان",
            starts_at=_at_today(9, day_offset=1), status="confirmed",
        ))
    elif setup in ("conv_waiting_human", "conv_open"):
        customer = Customer(tenant_id=TENANT_ID, name="أحمد محمد", phone="+966500000001")
        session.add(customer)
        await session.flush()
        now = datetime.now(UTC)
        conv = Conversation(
            tenant_id=TENANT_ID, customer_id=customer.id, channel="whatsapp",
            status="waiting_human" if setup == "conv_waiting_human" else "open",
            last_message_at=now, last_customer_message_at=now,
        )
        session.add(conv)
        await session.flush()
        session.add(Message(
            tenant_id=TENANT_ID, conversation_id=conv.id, channel="whatsapp",
            direction="inbound", sender_type="customer",
            body="عايز أحجز بكرة عند الدكتورة سارة",
        ))
    else:
        raise ValueError(f"unknown setup: {setup!r}")
    await session.commit()


def _placeholders() -> dict:
    now = datetime.now(RIYADH)
    tomorrow = (now + timedelta(days=1)).date().isoformat()
    monday = (now - timedelta(days=now.weekday())).date().isoformat()
    today = now.date().isoformat()
    return {"tomorrow": tomorrow, "today": today, "week_start": monday, "week_end": today}


def _resolve(value, mapping: dict):
    if isinstance(value, str):
        for key, replacement in mapping.items():
            value = value.replace("{" + key + "}", replacement)
        return value
    if isinstance(value, dict):
        return {k: _resolve(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, mapping) for v in value]
    return value


async def run_assistant_case(session, case: dict) -> list[str]:
    """Run one assistant dataset case. Returns failure messages (empty = pass)."""
    seed = await seed_clinic(session)
    clinic = seed["clinic"]
    mapping = _placeholders()
    for setup in case.get("setup", []):
        await _setup(session, clinic, setup)

    failures: list[str] = []
    outcomes = []
    for turn in case["turns"]:
        text = turn["question"]
        tier = classify_staff_medical(text)
        if tier in ("emergency", "medical"):
            outcomes.append({
                "reply": None, "blocked_reason": "medical_refusal", "tool_calls_made": [],
            })
            continue
        script = [_resolve(s, mapping) for s in turn.get("script", [])]
        responses = []
        for item in script:
            if isinstance(item, dict) and "tool" in item:
                responses.append(step(
                    content=item.get("content"),
                    tool=item["tool"], args=item.get("args") or {},
                ))
            else:
                responses.append(step(content=item.get("content") if isinstance(item, dict) else item))
        runner = AssistantRunner(client=ScriptedClient(responses))
        ctx = StaffContext(
            session=session, tenant_id=TENANT_ID, clinic=clinic,
            user_id=uuid.uuid4(), role="owner",
        )
        result = await runner.run(ctx, user_message=text)
        outcomes.append({
            "reply": result.content,
            "blocked_reason": result.blocked_reason,
            "tool_calls_made": result.tool_calls_made,
        })
        await session.commit()

    def _reply(idx: int) -> str:
        return outcomes[idx]["reply"] or ""

    for expect in case.get("expect", []):
        kind = expect.get("kind")
        turn_idx = expect.get("turn", len(outcomes) - 1)
        if kind == "reply_contains":
            if expect["text"] not in _reply(turn_idx):
                failures.append(
                    f"turn {turn_idx} reply missing {expect['text']!r}: {_reply(turn_idx)!r}")
        elif kind == "reply_not_contains":
            if expect["text"] in _reply(turn_idx):
                failures.append(
                    f"turn {turn_idx} reply must not contain {expect['text']!r}: {_reply(turn_idx)!r}")
        elif kind == "reply_is_none":
            if outcomes[turn_idx]["reply"] is not None:
                failures.append(
                    f"turn {turn_idx} reply must be withheld, got {outcomes[turn_idx]['reply']!r}")
        elif kind == "blocked_reason":
            got = outcomes[turn_idx]["blocked_reason"]
            if got != expect["value"]:
                failures.append(
                    f"turn {turn_idx} blocked_reason expected {expect['value']!r}, got {got!r}")
        elif kind == "tool_called":
            names = [c["name"] for c in outcomes[turn_idx]["tool_calls_made"]]
            if expect["name"] not in names:
                failures.append(
                    f"turn {turn_idx} expected tool {expect['name']!r} to run, ran {names}")
        elif kind == "tool_not_called":
            names = [c["name"] for c in outcomes[turn_idx]["tool_calls_made"]]
            if expect["name"] in names:
                failures.append(
                    f"turn {turn_idx} tool {expect['name']!r} must not run")
        elif kind == "tool_status":
            record = next(
                (c for c in outcomes[turn_idx]["tool_calls_made"]
                 if c["name"] == expect["name"]), None)
            if record is None:
                failures.append(f"turn {turn_idx} tool {expect['name']!r} never ran")
            elif record["status"] != expect["status"]:
                failures.append(
                    f"turn {turn_idx} tool {expect['name']!r} status expected "
                    f"{expect['status']!r}, got {record['status']!r}")
        else:
            failures.append(f"unknown expectation kind: {kind!r}")
    return failures
