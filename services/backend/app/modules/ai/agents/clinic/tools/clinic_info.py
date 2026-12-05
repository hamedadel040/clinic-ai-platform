"""Clinic information tool: get_clinic_info.

Ported from the store agent's ``tools/store.py`` (``get_store_info``)
per AGENT-CLINIC-PLAN.md §2 row 5: same shape (literal topics, ``all``
+ optional ``question`` ranking, 6000-char budget, ``truncated`` flag,
"absent policy = not published" rule), new topic vocabulary:

hours | location | doctors | services | prices | booking |
cancellation | deposit | insurance | preparation

The deposit rule keeps the store's authority semantics: the clinic's
``deposit_policy`` is authoritative (type, value, currency, basis,
min/max); null = no published rule, NOT zero deposit; only type
``none`` is an explicit no-deposit decision. Never compute a deposit
amount, never claim money was collected.

Ranking for ``all`` + ``question`` is a deterministic Python word-overlap
rank over the clinic's knowledge items (no embedding model — hours and
policies must not depend on a vendor call).
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app.modules.ai.agents.clinic.models import (
    ClinicKnowledgeItem,
    ClinicService,
    Doctor,
)
from app.modules.ai.agents.clinic.tools._shared import (
    _StrictArgs,
    _fold_arabic,
    _money,
    ToolContext,
    format_date_label,
)

_ClinicInfoTopic = Literal[
    "all",
    "hours",
    "location",
    "doctors",
    "services",
    "prices",
    "booking",
    "cancellation",
    "deposit",
    "insurance",
    "preparation",
]


class GetClinicInfoArgs(_StrictArgs):
    """Published facts, optionally narrowed to an exact topic.

    `question` only ranks the `all` topic. Specific topics are deterministic
    and never need semantic retrieval, even when a question is supplied.
    """

    topic: _ClinicInfoTopic = Field(
        default="all", description="Exact clinic topic, or all clinic info"
    )
    question: str | None = Field(default=None, min_length=1, max_length=1000)


def _hours_lines(clinic) -> list[str]:
    """Working hours as ready-to-quote lines (weekday names, no digits trap)."""
    lines = []
    for entry in clinic.working_hours or []:
        weekday = entry.get("weekday")
        open_at = entry.get("open")
        close_at = entry.get("close")
        if weekday is None or not open_at or not close_at:
            continue
        from app.modules.ai.agents.clinic.tools._shared import _ARABIC_WEEKDAYS

        lines.append(f"{_ARABIC_WEEKDAYS.get(int(weekday), '')}: من {open_at} إلى {close_at}")
    return lines


async def _knowledge_items(
    ctx: ToolContext, *, topic: str | None = None, question: str | None = None
) -> tuple[list[dict], str | None]:
    """Customer-facing knowledge rows, optionally ranked by a question."""
    query = select(ClinicKnowledgeItem).where(
        ClinicKnowledgeItem.tenant_id == ctx.tenant_id,
        ClinicKnowledgeItem.visibility == "customer_facing",
    )
    if topic is not None:
        query = query.where(
            ClinicKnowledgeItem.source_type == "policy",
            ClinicKnowledgeItem.source_ref == topic,
        )
    rows = (await ctx.session.execute(query)).scalars().all()
    items = [
        {"title": r.title, "content": r.content, "updated_at": r.updated_at.isoformat() if r.updated_at else None}
        for r in rows
    ]
    ranking: str | None = None
    if question:
        # Deterministic overlap rank (no embeddings): shared folded words.
        q_words = {w for w in _fold_arabic(question).split() if len(w) >= 3}
        def _score(item: dict) -> int:
            hay = _fold_arabic(f"{item['title']} {item['content']}")
            return sum(1 for w in q_words if w in hay)
        items.sort(key=_score, reverse=True)
        ranking = "by_relevance"
    return items, ranking


async def _get_clinic_info(
    ctx: ToolContext,
    *,
    topic: _ClinicInfoTopic = "all",
    question: str | None = None,
) -> dict:
    """Read published clinic facts, never calculate a deposit or mutate anything."""
    clinic = ctx.clinic
    _LIMIT = 30
    _BUDGET = 6000
    items: list[dict] = []
    ranking: str | None = None

    if topic == "all":
        knowledge, ranking = await _knowledge_items(ctx, question=question)
        items.extend(knowledge)
        hours = _hours_lines(clinic)
        if hours:
            items.append({"title": "مواعيد العمل", "content": "؛ ".join(hours), "updated_at": None})
        for branch in clinic.branches or []:
            items.append(
                {
                    "title": branch.get("name") or "الفرع",
                    "content": "، ".join(
                        part
                        for part in (
                            branch.get("address"),
                            branch.get("phone"),
                            branch.get("parking"),
                        )
                        if part
                    ),
                    "updated_at": None,
                }
            )
    elif topic == "hours":
        hours = _hours_lines(clinic)
        if hours:
            items.append({"title": "مواعيد العمل", "content": "؛ ".join(hours), "updated_at": None})
        knowledge, _ = await _knowledge_items(ctx, topic="hours")
        items.extend(knowledge)
    elif topic == "location":
        for branch in clinic.branches or []:
            items.append(
                {
                    "title": branch.get("name") or "العنوان",
                    "content": "، ".join(
                        part
                        for part in (
                            branch.get("address"),
                            branch.get("phone"),
                            branch.get("parking"),
                        )
                        if part
                    ),
                    "updated_at": None,
                }
            )
        knowledge, _ = await _knowledge_items(ctx, topic="location")
        items.extend(knowledge)
    elif topic == "doctors":
        rows = (
            await ctx.session.execute(
                select(Doctor).where(
                    Doctor.tenant_id == ctx.tenant_id,
                    Doctor.clinic_id == clinic.id,
                    Doctor.is_active.is_(True),
                )
            )
        ).scalars().all()
        for doctor in rows:
            items.append(
                {
                    "title": doctor.name,
                    "content": "، ".join(
                        part
                        for part in (doctor.title, doctor.specialty)
                        if part
                    ),
                    "updated_at": None,
                }
            )
        knowledge, _ = await _knowledge_items(ctx, topic="doctors")
        items.extend(knowledge)
    elif topic in {"services", "prices"}:
        rows = (
            await ctx.session.execute(
                select(ClinicService).where(
                    ClinicService.tenant_id == ctx.tenant_id,
                    ClinicService.clinic_id == clinic.id,
                    ClinicService.is_active.is_(True),
                )
            )
        ).scalars().all()
        for service in rows:
            content = service.description or ""
            if ctx.show_prices and service.price is not None:
                content = f"{content} — السعر: {_money(service.price)} {clinic.currency}".strip(" —")
            if service.duration_minutes:
                content = f"{content} — المدة: {service.duration_minutes} دقيقة".strip(" —")
            items.append({"title": service.name, "content": content, "updated_at": None})
        knowledge, _ = await _knowledge_items(ctx, topic=topic)
        items.extend(knowledge)
        if not ctx.show_prices:
            items.append(
                {
                    "title": "الأسعار",
                    "content": "الأسعار مش منشورة — الفريق بيأكد السعر.",
                    "updated_at": None,
                }
            )
    elif topic in {"booking", "cancellation", "insurance", "preparation"}:
        knowledge, _ = await _knowledge_items(ctx, topic=topic)
        items.extend(knowledge)
        policy_text = (clinic.policies or {}).get(topic)
        if policy_text:
            items.append({"title": topic, "content": policy_text, "updated_at": None})
        if topic == "insurance":
            if clinic.insurance:
                items.append(
                    {"title": "التأمين", "content": "، ".join(clinic.insurance), "updated_at": None}
                )
            if clinic.payment_methods:
                items.append(
                    {
                        "title": "طرق الدفع",
                        "content": "، ".join(clinic.payment_methods),
                        "updated_at": None,
                    }
                )
    elif topic == "deposit":
        knowledge, _ = await _knowledge_items(ctx, topic="deposit")
        items.extend(knowledge)

    # Token ceiling: content is clinic-authored Text with no upper bound,
    # so the pull stops at the budget instead of flooding the model's context.
    truncated = len(items) > _LIMIT
    kept: list[dict] = []
    spent = 0
    for item in items[:_LIMIT]:
        cost = len(item["title"]) + len(item["content"])
        if spent + cost > _BUDGET and kept:
            truncated = True
            break
        if cost > _BUDGET:
            item = dict(item, content=item["content"][: max(_BUDGET - len(item["title"]), 0)])
            cost = len(item["title"]) + len(item["content"])
            truncated = True
        kept.append(item)
        spent += cost

    result: dict = {"items": kept, "truncated": truncated}
    if topic in {"all", "deposit"}:
        policy = clinic.deposit_policy
        result["deposit_policy"] = (
            {
                "deposit_type": policy.get("deposit_type"),
                "deposit_value": _money(policy.get("deposit_value")),
                "currency": policy.get("currency") or clinic.currency,
                "calculation_base": policy.get("calculation_base"),
                "minimum_deposit": _money(policy.get("minimum_deposit")),
                "maximum_deposit": _money(policy.get("maximum_deposit")),
            }
            if policy is not None
            else None
        )
    if not kept and result.get("deposit_policy") is None:
        result["note"] = (
            "لا توجد معلومات منشورة مطابقة لهذا الطلب — متخترعش سياسة، قول إنها مش متاحة."
        )
    if ranking is not None:
        result["ranking"] = ranking
    return result
