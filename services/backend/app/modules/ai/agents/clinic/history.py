"""Conversation history — the agent's memory of this thread.

The runner used to build its model messages fresh every turn (system
prompt + context + the current message), so the agent could not see
what the patient said last turn or what it replied. The only cross-turn
memory was `shown_services`. This module loads the thread's recent
messages from the inbox `messages` table and hands them to the runner
as ordinary chat history.

Rules:
* Last N turns only (default 12 messages), oldest first, capped by
  characters so the history can never blow the context budget.
* The current inbound message is excluded by id when the caller knows
  it (the webhook stores the inbound row before fanning out; the chat
  endpoint persists it before running the turn) — otherwise the model
  would see its own question twice.
* Inbound → `user`, outbound from the agent/AI → `assistant`. Staff
  (human) replies are included too, as `assistant` — the model needs
  to know what the human already told the patient.
* Voice / image / other media without text become a short placeholder
  ("[رسالة صوتية]", "[صورة]") so the thread stays coherent without
  pretending the model heard or saw them.
* Deleted / empty rows are skipped. System messages are skipped — they
  are not the patient's words.

Grounding contract (R1/R5 fix, 2026-12-07): the model is shown this
history verbatim, numbers and all, so the verifier must recognise the
same numbers — a numeral the patient stated in an earlier turn, or
the agent / staff stated earlier in this thread, is a history echo,
not an invented fact (see ``grounding.check_grounding`` /
``check_unsourced_numerals``). ``split_history`` hands the call sites
both sides of the thread so every check — runner grounding,
coordinator grounding, numeric gate, verifier — judges the draft
against the same input the model saw. A price is never grounded by
an echo; only a tool fact may state one.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: Turns kept (messages, not pairs — 12 messages ≈ 6 exchanges).
DEFAULT_HISTORY_LIMIT = 12
#: Character budget for the whole history block (oldest turns drop first).
DEFAULT_HISTORY_CHARS = 6000

_MEDIA_PLACEHOLDER = {
    "voice": "[رسالة صوتية]",
    "image": "[صورة]",
    "video": "[فيديو]",
    "file": "[ملف]",
    "location": "[موقع]",
    "contact": "[جهة اتصال]",
}


async def load_history(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    *,
    limit: int = DEFAULT_HISTORY_LIMIT,
    max_chars: int = DEFAULT_HISTORY_CHARS,
    exclude_message_id: uuid.UUID | None = None,
) -> list[dict]:
    """Recent thread messages as chat history, oldest first.

    Returns `[{"role": "user"|"assistant", "content": ...}]`. Empty when
    the thread has no prior messages (first turn).
    """
    from app.modules.conversations.models import Message

    rows = (
        await session.execute(
            select(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.conversation_id == conversation_id,
                Message.deleted.is_(False),
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit + 1)  # one extra: the current inbound may be in here
        )
    ).scalars().all()

    history: list[dict] = []
    for row in rows:
        if exclude_message_id is not None and row.id == exclude_message_id:
            continue
        if row.direction == "inbound":
            role = "user"
        elif row.direction == "outbound":
            role = "assistant"
        else:  # pragma: no cover — direction is inbound|outbound
            continue
        if row.sender_type == "system":
            continue
        body = (row.body or "").strip()
        if not body:
            body = _MEDIA_PLACEHOLDER.get(row.content_type or "", "[مرفق]")
        history.append({"role": role, "content": body})
    history.reverse()

    # Character budget: drop the OLDEST turns first, keep the newest.
    total = sum(len(item["content"]) for item in history)
    while history and total > max_chars:
        total -= len(history.pop(0)["content"])
    return history[-limit:]


def split_history(
    history: list[dict] | None, *, current_message: str | None = None
) -> tuple[list[str], list[str]]:
    """Split a loaded history into (patient_messages, assistant_messages).

    ``current_message`` (this turn's inbound text) goes first in the
    patient list when given — the grounding checks treat the current
    message and the earlier turns uniformly, but the current message
    is the one the patient just wrote, so it leads. Each list is the
    plain message contents in thread order; empty contents are skipped.
    """
    patient_messages: list[str] = []
    assistant_messages: list[str] = []
    if current_message:
        patient_messages.append(current_message)
    for item in history or []:
        content = item.get("content") or ""
        if not content:
            continue
        if item.get("role") == "user":
            patient_messages.append(content)
        elif item.get("role") == "assistant":
            assistant_messages.append(content)
    return patient_messages, assistant_messages
