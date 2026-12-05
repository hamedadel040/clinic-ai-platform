"""Daily usage limits, ENFORCED (audit review-2 items 7b + 7c).

The clinic's ``limits`` JSON used to be recorded and displayed but
never acted on: spend could pass the daily LLM budget and the bot
could send past its daily message cap. Both are enforced here, at the
single choke point each:

* **LLM daily budget (7b)** — checked in ``run_clinic_turn`` before
  ANY model call (including the medical / image handover replies,
  which are themselves model calls). At/over budget the turn makes no
  model call, returns ``handover_reason="llm_daily_budget_exceeded"``
  with ``reply=None`` (never a canned patient line — the standing
  no-fixed-templates rule), and the block is recorded as an outbox
  event (``llm.budget_blocked``). The caller records the handover row,
  as for every other handover. A turn that starts under budget may
  still push spend over it — the next turn is the one that blocks.
* **Daily bot-message cap (7c)** — checked in the WhatsApp fan-out
  (``webhook_reply``) before the turn runs: once the conversation has
  sent ``max_bot_msgs_per_conversation_per_day`` bot messages in the
  clinic-local day, the bot sends nothing and hands the thread to a
  human (handover reason ``bot_message_cap_reached``). The cap is per
  conversation per day, counted on persisted outbound ``ai`` messages.

Defaults match the dashboard's (``llm_daily_budget_usd`` 3,
``max_bot_msgs_per_conversation_per_day`` 40); a missing, zero or
unparseable limit falls back to the default, exactly as the dashboard
reports it. "Today" is always the clinic-local calendar day.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events.writer import add_outbox_event
from app.modules.ai.agents.clinic.models import Clinic, LlmUsage
from app.modules.conversations.models import Message

#: Dashboard defaults (see GET /agent/config) — used when the clinic
#: has no explicit limit stored.
DEFAULT_LLM_DAILY_BUDGET_USD = 3.0
DEFAULT_MAX_BOT_MSGS_PER_CONVERSATION_PER_DAY = 40


def _limit_number(limits: dict | None, key: str) -> float:
    """A stored limit as a number, or 0 when missing/unparseable."""
    try:
        return float((limits or {}).get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def llm_daily_budget_usd(clinic: Clinic) -> float:
    """The clinic's daily LLM budget in USD (default 3)."""
    budget = _limit_number(getattr(clinic, "limits", None), "llm_daily_budget_usd")
    return budget if budget > 0 else DEFAULT_LLM_DAILY_BUDGET_USD


def max_bot_msgs_per_conversation_per_day(clinic: Clinic) -> int:
    """The clinic's daily bot-message cap per conversation (default 40)."""
    cap = _limit_number(
        getattr(clinic, "limits", None), "max_bot_msgs_per_conversation_per_day"
    )
    return int(cap) if cap > 0 else DEFAULT_MAX_BOT_MSGS_PER_CONVERSATION_PER_DAY


def clinic_today_str(timezone: str | None) -> str:
    """Today's date (YYYY-MM-DD) in the clinic's timezone."""
    try:
        tz = ZoneInfo(timezone) if timezone else ZoneInfo("Asia/Riyadh")
    except Exception:  # noqa: BLE001 — a bad tz string degrades to Riyadh
        tz = ZoneInfo("Asia/Riyadh")
    return datetime.now(tz).date().isoformat()


def _clinic_day_bounds(
    date_str: str, timezone: str | None
) -> tuple[datetime, datetime]:
    """UTC [start, end) for one clinic-local calendar day."""
    try:
        tz = ZoneInfo(timezone) if timezone else ZoneInfo("Asia/Riyadh")
    except Exception:  # noqa: BLE001 — a bad tz string degrades to Riyadh
        tz = ZoneInfo("Asia/Riyadh")
    day = datetime.fromisoformat(date_str).date()
    start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)
    return start, start + timedelta(days=1)


async def spend_today_usd(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    date_str: str,
) -> float:
    """Estimated LLM spend for the clinic on one day (``llm_usage`` sum)."""
    total = (
        await session.execute(
            select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(
                LlmUsage.tenant_id == tenant_id,
                LlmUsage.clinic_id == clinic_id,
                LlmUsage.date == date_str,
            )
        )
    ).scalar_one()
    return float(total or 0)


async def llm_budget_state(
    session: AsyncSession, clinic: Clinic, date_str: str | None = None
) -> dict:
    """Today's LLM budget state: spend, budget, remaining, exceeded."""
    day = date_str or clinic_today_str(getattr(clinic, "timezone", None))
    spend = await spend_today_usd(session, clinic.tenant_id, clinic.id, day)
    budget = llm_daily_budget_usd(clinic)
    return {
        "date": day,
        "spend_today_usd": round(spend, 4),
        "budget_usd": budget,
        "remaining_usd": round(max(budget - spend, 0.0), 4),
        "exceeded": spend >= budget,
    }


async def record_llm_budget_block(
    session: AsyncSession, clinic: Clinic, state: dict
) -> None:
    """Record a budget block durably (outbox event, same transaction).

    The handover row itself is recorded by the caller, as for every
    other handover; this event is the machine-readable record that a
    turn was refused for budget, with the numbers that decided it.
    """
    await add_outbox_event(
        session,
        aggregate_type="clinic",
        aggregate_id=clinic.id,
        event_type="llm.budget_blocked",
        tenant_id=clinic.tenant_id,
        payload={
            "date": state["date"],
            "spend_today_usd": state["spend_today_usd"],
            "budget_usd": state["budget_usd"],
        },
        producer="clinic-agent",
    )


async def bot_messages_today(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    timezone: str | None,
    date_str: str | None = None,
) -> int:
    """Bot (outbound ``ai``) messages sent in one conversation today."""
    day = date_str or clinic_today_str(timezone)
    start, end = _clinic_day_bounds(day, timezone)
    return int(
        (
            await session.execute(
                select(func.count()).select_from(Message).where(
                    Message.tenant_id == tenant_id,
                    Message.conversation_id == conversation_id,
                    Message.direction == "outbound",
                    Message.sender_type == "ai",
                    Message.created_at >= start,
                    Message.created_at < end,
                )
            )
        ).scalar_one()
    )


async def bot_cap_state(
    session: AsyncSession,
    clinic: Clinic,
    conversation_id: uuid.UUID,
    date_str: str | None = None,
) -> dict:
    """The bot-message cap state for one conversation today."""
    sent = await bot_messages_today(
        session, clinic.tenant_id, conversation_id,
        getattr(clinic, "timezone", None), date_str,
    )
    cap = max_bot_msgs_per_conversation_per_day(clinic)
    return {
        "sent_today": sent,
        "cap": cap,
        "remaining": max(cap - sent, 0),
        "reached": sent >= cap,
    }


async def conversations_at_bot_cap_today(
    session: AsyncSession, clinic: Clinic, date_str: str | None = None
) -> int:
    """How many of the clinic's conversations hit the bot cap today.

    The clinic-wide aggregate the dashboard shows next to the cap —
    the cap itself is per conversation, so this is the number that
    says whether it is biting.
    """
    day = date_str or clinic_today_str(getattr(clinic, "timezone", None))
    start, end = _clinic_day_bounds(day, getattr(clinic, "timezone", None))
    cap = max_bot_msgs_per_conversation_per_day(clinic)
    rows = (
        await session.execute(
            select(Message.conversation_id, func.count())
            .where(
                Message.tenant_id == clinic.tenant_id,
                Message.direction == "outbound",
                Message.sender_type == "ai",
                Message.created_at >= start,
                Message.created_at < end,
            )
            .group_by(Message.conversation_id)
        )
    ).all()
    return sum(1 for _, count in rows if count >= cap)


#: Defaults for the P2-3 caps (0 = unlimited — opt-in per clinic).
DEFAULT_MAX_TOKENS_PER_DAY = 0
DEFAULT_MAX_TURNS_PER_CONVERSATION_PER_DAY = 0


def max_tokens_per_day(clinic: Clinic) -> int:
    """Per-tenant daily token cap (0 = unlimited)."""
    cap = _limit_number(getattr(clinic, "limits", None), "max_tokens_per_day")
    return int(cap) if cap > 0 else DEFAULT_MAX_TOKENS_PER_DAY


def max_turns_per_conversation_per_day(clinic: Clinic) -> int:
    """Per-conversation daily turn budget (0 = unlimited)."""
    cap = _limit_number(
        getattr(clinic, "limits", None), "max_turns_per_conversation_per_day"
    )
    return int(cap) if cap > 0 else DEFAULT_MAX_TURNS_PER_CONVERSATION_PER_DAY


async def tokens_today(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    clinic_id: uuid.UUID,
    date_str: str,
) -> int:
    """LLM tokens (in + out) recorded for the clinic on one day."""
    total = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(LlmUsage.tokens_in + LlmUsage.tokens_out), 0
                )
            ).where(
                LlmUsage.tenant_id == tenant_id,
                LlmUsage.clinic_id == clinic_id,
                LlmUsage.date == date_str,
            )
        )
    ).scalar_one()
    return int(total or 0)


async def token_cap_state(
    session: AsyncSession, clinic: Clinic, date_str: str | None = None
) -> dict:
    """Today's token-cap state: tokens used, cap, exceeded."""
    day = date_str or clinic_today_str(getattr(clinic, "timezone", None))
    used = await tokens_today(session, clinic.tenant_id, clinic.id, day)
    cap = max_tokens_per_day(clinic)
    return {
        "date": day,
        "tokens_today": used,
        "cap": cap,
        "exceeded": cap > 0 and used >= cap,
    }


async def turn_budget_state(
    session: AsyncSession,
    clinic: Clinic,
    conversation_id: uuid.UUID,
    date_str: str | None = None,
) -> dict:
    """Today's per-conversation turn budget state (traces count turns)."""
    from app.modules.ai.agents.clinic.models import AgentTrace

    day = date_str or clinic_today_str(getattr(clinic, "timezone", None))
    start, end = _clinic_day_bounds(day, getattr(clinic, "timezone", None))
    turns = int(
        (
            await session.execute(
                select(func.count()).select_from(AgentTrace).where(
                    AgentTrace.tenant_id == clinic.tenant_id,
                    AgentTrace.conversation_id == conversation_id,
                    AgentTrace.created_at >= start,
                    AgentTrace.created_at < end,
                )
            )
        ).scalar_one()
    )
    cap = max_turns_per_conversation_per_day(clinic)
    return {
        "date": day,
        "turns_today": turns,
        "cap": cap,
        "exceeded": cap > 0 and turns >= cap,
    }
