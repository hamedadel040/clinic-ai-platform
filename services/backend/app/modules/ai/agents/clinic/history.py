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
