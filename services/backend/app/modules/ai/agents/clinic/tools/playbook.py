"""Clinic playbook tool: find_clinic_playbook.

Ported from the store agent's ``tools/support.py`` (``find_support_playbook``)
per AGENT-CLINIC-PLAN.md §2 row 7 — the matching machinery is reused
verbatim in spirit (Arabic folding, stopwords, clitic stripping,
word arms, "topic word + ≥half words" rule), but the matching runs in
Python over the clinic's own playbook rows instead of Postgres
(``tsquery`` / ``ILIKE`` arms do not exist on SQLite; the same folding
rules apply on both sides).

Content is re-skinned: pain/swelling after treatment, "can I eat after
a filling", appointment confusion, insurance questions, "what should I
bring", prep instructions. NEVER medical content — a playbook must not
answer a medical question; that is a handover (see the prompt's medical
boundary and ``tools/handover.py``).
"""

from __future__ import annotations

import uuid

from pydantic import Field
from sqlalchemy import select

from app.modules.ai.agents.clinic.models import ClinicPlaybook
from app.modules.ai.agents.clinic.tools._shared import (
    _StrictArgs,
    _fold_arabic,
    _strip_clitic,
    _word_arms,
    ToolContext,
)


class FindClinicPlaybookArgs(_StrictArgs):
    """The patient's problem in their own words."""

    problem: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=3, ge=1, le=5)


# Function words carry no topic. Matched as substrings they hit inside other
# words ("في" inside "فين"), so a question that shares nothing with a
# playbook still "matched" it. Folded spellings, like the text.
_PLAYBOOK_STOPWORDS = frozenset(
    _fold_arabic(w)
    for w in (
        # particles and pronouns
        "في فى من علي على الي الى عن مع ده دي دا هو هي انا انت احنا يا ما لا ان "
        "ليا ليك لي لك عليا عليه عليها معايا معاه ليه بتاعي بتاعتي بتاع "
        # question and request words
        "ايه ازاي امتي امتى فين هل ممكن عايز عايزه عاوز عاوزه اعرف اعرفه "
        # fillers, politeness, tense markers
        "لو لما مش كل بس كده اوي قوي جدا اهلا شكرا تمام عندكم عندي اللي "
        "لسه دلوقتي بقي بقى حاولت جربت"
    ).split()
)


# Words that describe THAT something is wrong, not WHAT. They appear in every
# kind of complaint, so matching on one alone sends a patient to the wrong
# fix. They still count toward a match when a topic word agrees; they just
# cannot be the only evidence.
_PLAYBOOK_GENERIC = frozenset(
    _fold_arabic(w)
    for w in {
        "غلط",
        "غلطه",
        "غلطات",
        "مشكله",
        "مشاكل",
        "عطل",
        "خربان",
        "بايظ",
        "مش",
        "شغال",
        "حاجه",
        "حاجات",
        "موضوع",
        "وحش",
        "سيء",
        "كويس",
        "تاني",
        "تانيه",
        "جديد",
        "وجع",
        "الم",
        "الم",
    }
)


def _problem_words(problem: str) -> list[str]:
    """Folded, de-duplicated content words of the patient's problem."""
    return list(
        dict.fromkeys(
            stem
            for raw in _fold_arabic(problem).split()
            if raw and raw not in _PLAYBOOK_STOPWORDS
            for stem in (_strip_clitic(raw),)
            if stem not in _PLAYBOOK_STOPWORDS
        )
    )[:8]


def screen_playbook_content(title: str, problem: str, steps: list) -> str | None:
    """Screen staff-authored playbook content (P2-2, write-time helper).

    Returns a failure reason when the title/problem/steps carry
    medical-advice shapes — the dashboard should refuse such a
    playbook at write time; the read path below refuses it too.
    """
    from app.modules.ai.agents.clinic.medical import draft_contains_medical_advice

    text = " ".join([title or "", problem or ""] + [str(s) for s in (steps or [])])
    if draft_contains_medical_advice(text):
        return "medical_advice_shape"
    return None


async def _find_clinic_playbook(
    ctx: ToolContext, *, problem: str, limit: int = 3
) -> dict:
    """Recurring problems the clinic wrote a solution for, best match first.

    Deterministic: no embedding model, so a vendor outage cannot take
    support answers down. ``matched`` is explicit so "no playbook" is a
    stated fact the model hands over on, never a guess it fills in.
    """
    words = _problem_words(problem)
    if not words:
        return {"matched": 0, "playbooks": []}
    topic = [w for w in words if w not in _PLAYBOOK_GENERIC]
    if not topic:
        # Only generic complaint words: nothing says WHAT is wrong, so no
        # playbook can be the right one. Hand over, do not guess.
        return {"matched": 0, "playbooks": []}
    min_hits = max(1, (len(words) + 1) // 2)

    rows = (
        await ctx.session.execute(
            select(ClinicPlaybook)
            .where(
                ClinicPlaybook.tenant_id == ctx.tenant_id,
                ClinicPlaybook.is_active.is_(True),
            )
            .order_by(ClinicPlaybook.updated_at.desc())
        )
    ).scalars().all()

    scored: list[tuple[int, ClinicPlaybook]] = []
    for row in rows:
        # P2-2 read-time screen: a playbook carrying medical-advice
        # shapes never reaches the model, however it got written.
        if screen_playbook_content(row.title, row.problem, list(row.steps or [])) is not None:
            continue
        haystack = _fold_arabic(f"{row.title} {row.problem}")
        hits = sum(
            1 for word in words if any(arm in haystack for arm in _word_arms(word))
        )
        topic_hits = sum(
            1 for word in topic if any(arm in haystack for arm in _word_arms(word))
        )
        if topic_hits >= 1 and hits >= min_hits:
            scored.append((hits, row))
    scored.sort(key=lambda item: -item[0])
    return {
        "matched": len(scored),
        "playbooks": [
            {
                "title": row.title,
                "problem": row.problem,
                "steps": list(row.steps or []),
                "escalate_when": row.escalate_when,
            }
            for _hits, row in scored[:limit]
        ],
    }
