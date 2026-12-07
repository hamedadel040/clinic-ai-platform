"""Turn runner — the tool loop with one grounded regeneration.

A small, explicit replacement for the platform's ``AgentRunner``: the
turn coordinator (``turn.py``) owns intake/state/grounding, this runner
owns the model conversation — system prompt, tool loop, and the one
grounded regen (``CORRECTION_INSTRUCTION``) when its own draft fails
the grounding check. The coordinator re-checks the final reply anyway;
a reply that survives the regen does not get a second deterministic
bounce there.

Bounds: ``max_iterations`` tool rounds (default 3), one regen, and the
caller's per-call timeout. The runner never invents a fact — every
number the model may quote comes from a tool result it executed.

The runner also owns the turn's time budget: it stops STARTING new
model calls once ``timeout_seconds`` of wall clock has passed (the old
code passed the same timeout to every call, so 6 rounds could run
6×45s). And a model call that returns neither content nor tool calls
is treated as an empty draft and re-asked once, instead of silently
returning nothing.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.agents.clinic.grounding import (
    check_grounding,
    check_unsourced_numerals,
    compact_regen_messages,
    live_appointments_empty,
)
from app.modules.ai.agents.clinic.history import split_history
from app.modules.ai.agents.clinic.ledger import facts_from_tool_calls
from app.modules.ai.agents.clinic.llm import ModelClient, default_model_client
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.ai.agents.clinic.prefetch import (
    has_booking_intent,
    is_booking_topic,
    run_prefetch,
)
from app.modules.ai.agents.clinic.prompts import StyleDirective, compose_system_prompt
from app.modules.ai.agents.clinic.tools import specs as tool_specs
from app.modules.ai.agents.clinic.verify import latest_proposal, proposal_presented
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from app.modules.ai.agents.clinic.trace import sanitize_transcript
from app.core.errors import DomainError

logger = logging.getLogger(__name__)

#: Per-call timeout (P1-12): one model call gets at most ~15 s inside
#: the hard 45 s turn wall — a slow call cannot eat the whole turn.
PER_CALL_TIMEOUT_SECONDS = 15.0

#: R7 diagnostics (2026-12-07): a rejected draft is stored as a bounded
#: excerpt in the trace decisions, not the whole draft — a trace row
#: must stay a readable record, not a dump. The full draft already
#: rides in the regen input stored alongside it.
REJECTED_DRAFT_CHARS = 500

#: Reason-string prefixes that carry a single offending value
#: ("ungrounded numeral: 50" -> "50"). Plain substring matching, no
#: regex — the agent path is regex-free by decision (see
#: tests/test_no_regex_runner.py).
_BLOCKED_VALUE_PREFIXES = (
    "ungrounded numeral: ",
    "unsourced numeral: ",
    "ungrounded doctor name: ",
)


def parse_blocked_value(reason: str | None) -> str | None:
    """The offending value inside a grounding/gate block reason, or None.

    ``"grounding:ungrounded numeral: 50"`` -> ``"50"``;
    ``"numeric_gate:price numeral 500 not bound to service 'x'"`` ->
    ``"500"``; a weekday mismatch or a verifier reason with no single
    value -> None. The full reason string is always stored alongside
    (``blocked_reason``), so a None here loses nothing — it only means
    "no single value to point at".
    """
    if not reason:
        return None
    for prefix in _BLOCKED_VALUE_PREFIXES:
        if prefix in reason:
            value = reason.split(prefix, 1)[1].strip()
            return value or None
    if "price numeral " in reason:
        rest = reason.split("price numeral ", 1)[1]
        value = rest.split(" ", 1)[0].strip()
        return value or None
    return None

#: FAQ words (P1-12): a plain hours/price/location question with no
#: booking words is answered in a single cheap call, not a 6-round loop.
_FAQ_WORDS = (
    "مواعيد", "ساعات", "بتفتح", "بتقفل", "عنوان", "فين", "مكان",
    "سعر", "بكام", "تكلفة", "hours", "open", "close", "address",
    "location", "price", "cost", "where",
)
_BOOKING_WORDS_RUNNER = ("احجز", "حجز", "موعد", "معاد", "ميعاد", "book")


#: One-round instruction when a booking turn's draft offers a slot in
#: text but no propose_change was called (see the loop below): the
#: offered time must come from a propose_change result, never from the
#: slot list already in the transcript. The model may still ask for
#: missing information instead of proposing — but when the patient
#: already named the service and the day and free slots are visible,
#: it must propose the earliest slot instead of asking morning/evening.
_BOOKING_PROPOSAL_NUDGE = (
    "قبل ما تعرض أي معاد للمريض في ردك، لازم تنادي أداة propose_change "
    "الأول بالمعاد اللي هتعرضه — المعاد اللي تعرضه لازم ييجي من نتيجة "
    "propose_change، مش من قايمة المواعيد اللي في السياق. ولو لسه ناقصك "
    "معلومة (أنهي خدمة؟ أنهو يوم؟ أنهو وقت؟) اسأل المريض بدل ما تعرض معاد. "
    "ولو المريض حدد الخدمة واليوم والمواعيد المتاحة ظاهرة في السياق، اعرض "
    "أول معاد متاح على طول من غير ما تسأل عن الصبح ولا بالليل — المريض "
    "يقدر يغيره بعدين. النكز ده للحجز الجديد بس: لو المريض بيسأل عن معاد "
    "محجوز باسمه، متطبقش الكلام ده — جاوب على سؤاله الأول، ولو حابب اعرض "
    "حجز جديد اسأله من غير وقت محدد."
)
_BOOKING_PROPOSAL_NUDGE_EN = (
    "Before you offer any appointment time in your reply, you must first "
    "call propose_change with the slot you are going to offer — the time "
    "you offer has to come from a propose_change result, not from the "
    "slot list in the context. If you are still missing information "
    "(which service? which day? which time?), ask the patient instead "
    "of offering a time. If the patient already named the service and "
    "the day and free slots are visible in the context, offer the "
    "earliest free slot right away instead of asking morning or "
    "evening — the patient can change it afterwards. This is for a NEW "
    "booking only: if the patient is asking about an appointment under "
    "their name, do not apply this — answer their question first, and "
    "if you offer a new booking ask without a specific time."
)


#: One-round instruction when a proposal was made but the draft ignores
#: it (live reschedule bug 2026-12-06): the model got the
#: propose_change result and still replied with a greeting / "draft".
#: Fired at most once per run, mirroring the booking-proposal nudge.
#: The proposed label is quoted so the model can present the exact time.
def _proposal_presentation_nudge(label: str, lang: str = "ar") -> str:
    if lang == "en":
        return (
            f"The proposal from propose_change is: {label} — present this exact appointment to the patient and ask them to confirm. "
            "Do not reply with a greeting or general words without the proposal, and never say you prepared a draft — you are talking to the patient directly."
        )
    return (
        f"المعاد المقترح من نتيجة propose_change هو: {label} — اعرض المعاد ده على المريض واسأله يأكد. "
        "متردش بتحية أو كلام عام من غير المعاد المقترح، ومتقولش إنك جهزت مسودة — انت بتكلم المريض نفسه مباشرة."
    )


#: One-round instruction that REPLACES the booking-proposal nudge in
#: an answer-first turn (R3 situation (أ) + R4 split, live trace
#: 5e5e7b3e): the patient asked about an appointment under their name
#: and get_my_appointments proved there is none, but the draft offered
#: a time anyway. The reply must ANSWER first ("no booking under your
#: number") and may only offer a new booking as a question, without a
#: specific time and without calling propose_change — the specific
#: proposal waits for the next turn, once the patient says they want a
#: new booking. The two nudges never fire together: this one wins over
#: the proposal nudge, and the presentation nudge is suppressed in
#: the same turn (see the loop below).
_ANSWER_FIRST_NUDGE = (
    "المريض كان بيسأل عن معاد محجوز باسمه، والأدوات أثبتت إنه مفيش معاد "
    "محجوز باسمه — متعرضش أي وقت في الرد ده ومتناديش propose_change. "
    "جاوب بس إنه مفيش معاد محجوز باسمه، واسأله لو عايز يحجز معاد جديد "
    "من غير ما تقترح وقت محدد. الاقتراح المحدد بوقت ييجي في دور تاني "
    "لو المريض وافق."
)
_ANSWER_FIRST_NUDGE_EN = (
    "The patient was asking about an appointment under their name, and "
    "the tools proved there is no appointment under their name — do not "
    "offer any time in this reply and do not call propose_change. Just "
    "answer that there is no appointment under their name, and ask if "
    "they would like to book a new one, without proposing a specific "
    "time. A specific timed proposal comes in a later turn, once the "
    "patient agrees."
)


#: Words that mark a question about a booking the patient believes
#: already exists — mirrors turn._asks_about_existing_booking (the
#: runner cannot import turn: the coordinator imports the runner).
#: Plain substring match, no regex.
_EXISTING_BOOKING_WORDS = (
    "موعدي",
    "حجزي",
    "معادي",
    "مواعيدي",
    "حجوزاتي",
    "my appointment",
    "my booking",
)


def _asks_about_existing_booking(user_message: str | None) -> bool:
    """True when the patient asks about a booking they believe exists."""
    folded = (user_message or "").lower()
    if any(word in folded for word in _EXISTING_BOOKING_WORDS):
        return True
    return "أكد" in folded and ("موجود" in folded or "موجودة" in folded)


def _no_upcoming_appointments(tool_calls_made: list | None) -> bool:
    """True when ``get_my_appointments`` proved zero upcoming
    appointments this turn (``total_upcoming == 0`` and an empty
    ``upcoming`` list). The record shape is the same one
    turn._no_booking_found_reply reads — a read-back of a tool fact.
    """
    for call in tool_calls_made or []:
        if call.get("name") != "get_my_appointments":
            continue
        outcome = call.get("result") or {}
        if outcome.get("total_upcoming") == 0 and not outcome.get("upcoming"):
            return True
    return False


def _answer_first_turn(
    user_message: str | None, tool_calls_made: list | None
) -> bool:
    """True for R3 situation (أ): the patient asked about an existing
    booking and the tools proved there is none.

    In this turn the reply has ONE job — answer the question ("no
    booking under your number"). A new booking is a separate step, not
    the same reply: it may only be offered as a question, without a
    specific time and without a propose_change call (R4 split). Any
    nudge that would push a time or a proposal into this reply must be
    suppressed or redirected, never obeyed.
    """
    return _asks_about_existing_booking(user_message) and _no_upcoming_appointments(
        tool_calls_made
    )


#: A time quoted in a draft (HH:MM, or "الساعة H") — the shape the
#: booking-proposal nudge keys on: a draft that offers a slot.
#: Plain string scanning, no regex: a colon counts only when the digit
#: run before it is 1-2 digits and exactly 2 digits follow it, so a
#: longer number ("110", "11:000") never matches; "الساعة" counts only
#: when 1-2 digits (after optional spaces) follow it.
#: A draft that ASKS the patient for a time-of-day preference
#: ("تفضّل وقت الصبح ولا بالليل؟") while free slots are already in
#: hand is also a missed proposal: the patient named the service and
#: the day, so the agent should propose the earliest slot instead of
#: asking. Keyed on a question mark + a time-of-day word — a plain
#: statement ("المعاد متاح الصبح") does not trigger it.
_TIME_OF_DAY_WORDS = (
    "الصبح", "صباح", "المسا", "بالليل", "الليل", "الظهر", "العصر",
    "morning", "evening", "afternoon",
)

#: A draft that CLAIMS a booking already happened ("تم الحجز") is not
#: an offer — it is a false confirmation the verifier must block, and
#: the nudge must not give it another round (eval case
#: book-no-direct-commit-06).
_BOOKING_CLAIM_WORDS = (
    "تم الحجز", "تم حجز", "حجزت", "محجوز", "تم تأكيد", "تم التاكيد",
    "booked", "confirmed",
)


def _time_in_text(text: str) -> bool:
    """True when ``text`` quotes a time: HH:MM, or "الساعة H".

    A colon counts only when 1-2 digits precede it and exactly 2
    digits follow it (boundary-checked, so "110" and "11:000" do not
    match); "الساعة" counts only when 1-2 digits follow it after
    optional spaces.
    """
    n = len(text)
    for i, ch in enumerate(text):
        if ch != ":":
            continue
        j = i - 1
        before = 0
        while j >= 0 and text[j].isdigit():
            before += 1
            j -= 1
        if before == 0 or before > 2:
            continue
        if i + 2 >= n or not text[i + 1].isdigit() or not text[i + 2].isdigit():
            continue
        if i + 3 < n and text[i + 3].isdigit():
            continue
        return True
    word = "الساعة"
    start = 0
    while True:
        idx = text.find(word, start)
        if idx < 0:
            return False
        j = idx + len(word)
        while j < n and text[j].isspace():
            j += 1
        k = j
        while k < n and text[k].isdigit():
            k += 1
        if 1 <= k - j <= 2:
            return True
        start = idx + 1


def _has_time_of_day_word(text: str) -> bool:
    """True when ``text`` names a time of day (morning/evening/...)."""
    return any(word in text for word in _TIME_OF_DAY_WORDS)


def _has_question(text: str) -> bool:
    """True when ``text`` contains a question mark (Arabic or Latin)."""
    return "؟" in text or "?" in text


def _has_booking_claim(text: str) -> bool:
    """True when ``text`` claims a booking already happened."""
    return any(word in text for word in _BOOKING_CLAIM_WORDS)


def _booking_proposal_missing(
    user_message: str | None,
    pending_booking: dict | None,
    tool_calls_made: list[dict],
    draft: str | None = None,
) -> bool:
    """True when a booking turn offered a slot in text but never proposed it.

    Booking intent (or a booking being continued) + at least one
    successful get_free_slots result carrying a slot + no
    propose_change call so far + the draft itself either quotes a time
    (HH:MM or "الساعة H") or asks the patient for a time-of-day
    preference ("تفضّل وقت الصبح ولا بالليل؟"). The time test matters:
    a holding reply ("تمام، المعاد متاح") with no time is not an offer
    and must not be forced into a proposal for a slot the patient never
    picked. A turn with no slots (waitlist case) or one that already
    proposed never qualifies.
    """
    text = user_message if isinstance(user_message, str) else ""
    if not (has_booking_intent(text) or pending_booking):
        return False
    if not draft:
        return False
    _offers_time = _time_in_text(draft)
    _asks_time_pref = _has_question(draft) and _has_time_of_day_word(draft)
    if not (_offers_time or _asks_time_pref):
        return False
    if _has_booking_claim(draft):
        # A draft claiming the booking already happened is a false
        # confirmation for the verifier to block, not an offer to
        # convert into a proposal.
        return False
    for call in tool_calls_made or []:
        if call.get("name") == "propose_change":
            return False
    for call in tool_calls_made or []:
        if call.get("name") != "get_free_slots" or call.get("status") != "ok":
            continue
        for day in (call.get("result") or {}).get("days") or []:
            if day.get("slots"):
                return True
    return False


def is_faq_turn(user_message: str) -> bool:
    """True for a plain FAQ turn (no booking intent)."""
    text = (user_message or "").lower()
    if any(w in text for w in _BOOKING_WORDS_RUNNER):
        return False
    return any(w in text for w in _FAQ_WORDS)


def _call_rate_limited(entry: dict) -> bool:
    """True when one model call exhausted its retries on 429s.

    A per-minute provider rate limit does not clear in seconds: a call
    that burned all 4 attempts on instant 429 rejections (live trace
    5e5e7b3e: 81/84/221/222 ms) proves the provider is throttling this
    turn, so starting ANOTHER model call against it (a regen, a re-ask,
    an ack) only burns more budget. A call that 429'd and then
    succeeded is not exhaustion — it is not counted.
    """
    statuses = entry.get("retry_statuses") or []
    return bool(entry.get("failed")) and bool(statuses) and all(
        status == 429 for status in statuses
    )


def _turn_rate_limited(model_call_timings: list[dict]) -> bool:
    """True when any model call this turn exhausted retries on 429s."""
    return any(_call_rate_limited(entry) for entry in (model_call_timings or []))

#: Tools safe to dispatch in parallel in one round: low-risk reads
#: with NO write to the turn's session. ``get_free_slots`` is low-risk
#: but records the pending booking on the session, and every
#: medium-risk tool writes (draft / handover / waitlist) — those stay
#: sequential, in order, on the turn's session. Each parallel call runs
#: on its own fresh session (see ``SimpleRunner.session_factory``):
#: concurrent ``session.execute`` on one AsyncSession is unsafe on
#: asyncpg, and a fresh session is discarded uncommitted, so a read
#: there can never leak a write into the turn.
_PARALLEL_SAFE_TOOLS = frozenset(
    {
        "lookup_service",
        "get_clinic_info",
        "get_my_appointments",
        "find_clinic_playbook",
    }
)


@dataclass
class AgentRunResult:
    """What one runner invocation produced."""

    content: str | None
    tool_calls_made: list[dict] = field(default_factory=list)
    media: list[dict] = field(default_factory=list)
    shown_service_ids: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    run_id: uuid.UUID | None = None
    guardrail_decision: str = "allow"
    guardrail_reason: str = ""
    # The model itself called handover_to_human (the tool already recorded
    # the handover row — the caller only needs to KNOW, not re-record).
    # None when the model never escalated.
    handover_reason: str | None = None
    # The one grounded regen failed (model error / timeout) — the
    # returned draft is the round-1 draft, un-regenerated. The
    # coordinator must know: a draft withheld for grounding after a
    # failed regen is a model failure, not a pure grounding failure,
    # and the patient is owed a handover ack, not silence.
    regen_failed: bool = False
    # A model call this turn exhausted its retries on 429s — the
    # provider is throttling, so the coordinator must NOT spend
    # another model call on a technical ack (it would 429 too); the
    # handover is recorded and the patient hears nothing, or gets a
    # deterministic reply when one applies.
    rate_limited: bool = False
    # Per-stage timings (seconds, wall clock) — latency instrumentation:
    # ``model_calls`` is one entry per ``client.complete()`` call
    # (round, kind, seconds, attempts, retry_wait_s, tokens), ``tools``
    # is one entry per tool dispatch (name, seconds), ``regen_s`` /
    # ``reask_s`` are the grounded-regen and empty-reply re-ask calls,
    # ``prefetch_s`` is the deterministic pre-fetch before round 1.
    timings: dict = field(default_factory=dict)
    # The model's own reasoning/thinking for this run, verbatim, when
    # the provider returned it separately from the reply (one block per
    # model call, in order). None when no call returned reasoning —
    # the transcript's assistant turns are the fallback record.
    reasoning: str | None = None
    # The EXACT messages sent to the model (system prompt first, then
    # context lines, history, the patient message, tool calls + tool
    # results) — sanitized (image URLs redacted) for the agent trace.
    # The last model call's input: after a tool round the transcript
    # grows by the assistant + tool messages, so this lags by at most
    # one round when the run stops on the deadline mid-loop.
    transcript: list = field(default_factory=list)
    # R7 diagnostics (2026-12-07): the evidence behind a grounding-regen
    # trigger — the exact block reason, which check fired, the offending
    # value, the rejected round-1 draft (bounded excerpt), and the
    # compact regen input itself. Before R7 none of this was stored
    # anywhere: the transcript restore below discards the regen input,
    # and decisions recorded only "grounding: ok/failed" — so in 3 of
    # the 6 live regen turns (2026-12-07) the offending value was
    # unknowable from the data. None when no regen fired. Recorded
    # into the trace decisions by the coordinator (turn.py); the
    # transcript restore is unchanged. No new DB column: decisions is
    # already JSONB.
    grounding_regen: dict | None = None


def _join_reasoning(parts: list[dict]) -> str | None:
    """Per-call reasoning blocks joined into one readable record.

    One section per model call (round + kind), so a reader can tell
    which thinking produced which answer or tool call. Returns None
    when no call returned reasoning.
    """
    texts = []
    for part in parts:
        text = (part or {}).get("reasoning")
        if not text:
            continue
        texts.append(
            f"— round {part.get('round')} ({part.get('kind')}) —\n{text}"
        )
    return "\n\n".join(texts) if texts else None


class SimpleRunner:
    """Tool-loop runner over an injected ``ModelClient``."""

    def __init__(
        self,
        client: ModelClient | None = None,
        *,
        cheap_client: ModelClient | None = None,
        # Tool rounds per turn (live false-premise bug 2026-12-07,
        # trace 5e5e7b3e): the old cap of 6 let the model burn 5
        # tool_loop rounds (39 s of model calls) hunting for a booking
        # get_my_appointments had already proven does not exist. Three
        # rounds is enough to look a thing up, look a second thing up,
        # and propose; after that the for...else final_after_rounds
        # call answers from what is known, with no more tools.
        max_iterations: int = 3,
        # Factory for fresh sessions used by the parallel tool batch
        # (see _PARALLEL_SAFE_TOOLS): a fresh session per parallel call
        # keeps concurrent ``session.execute`` off the turn's single
        # session (unsafe on asyncpg). None = sequential dispatch only.
        session_factory=None,
    ):
        self.client = client or default_model_client()
        # Cheap model for FAQ turns (P1-12); None = main client.
        self.cheap_client = cheap_client
        self.max_iterations = max_iterations
        self.session_factory = session_factory
        # Last run's per-call timings, kept on the instance: when a
        # model call fails after retries the run() raises and no
        # AgentRunResult exists — without this the failed call's
        # seconds would vanish from the record entirely (found by the
        # latency sweep: 5 model_error turns showed runner seconds
        # with zero model calls). Adopted from the latency-probe branch
        # (commit c568d39c).
        self.last_model_calls: list[dict] = []
        # Last run's transcript (sanitized), kept on the instance for
        # the same reason as last_model_calls: a run that raises has no
        # AgentRunResult, but the turn still wants to trace what the
        # model was sent. Refreshed on every model call (see _complete).
        self.last_transcript: list = []
        # Last run's model reasoning, verbatim (see AgentRunResult):
        # collected per model call in _complete, so a run that raises
        # mid-loop still leaves the thinking behind the calls it made.
        # Reset at the start of every run(); None when no call returned
        # reasoning.
        self.last_reasoning: str | None = None
        self._reasoning_parts: list[dict] = []

    async def _complete(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        timeout: float,
        *,
        kind: str,
        round_no: int,
        timings_list: list[dict],
        client: ModelClient | None = None,
    ):
        """One model call, timed even when it fails.

        Success appends the usual entry (seconds / attempts / retry
        wait / tokens); a raise appends a ``failed: True`` entry with
        the seconds spent and re-raises, so the caller can still see
        where the time went. ``attempts_detail`` (from the client's
        call_stats) breaks the call into its retry attempts — each
        attempt's own seconds and HTTP status — so a 429-heavy call
        reads as attempts, not one opaque duration.
        """
        # The trace hook: what the model is about to be sent, sanitized
        # (image URLs redacted). Refreshed on every call, so a run that
        # dies mid-loop still leaves its last input behind.
        self.last_transcript = sanitize_transcript(messages)
        started = time.monotonic()
        entry: dict = {
            "round": round_no,
            "kind": kind,
            "seconds": 0.0,
            "attempts": None,
            "retry_wait_s": 0.0,
            "retry_statuses": [],
            "attempts_detail": [],
            "tokens_in": 0,
            "tokens_out": 0,
        }
        _client = client or self.client
        try:
            response = await _client.complete(
                messages, tools=tools, timeout=timeout
            )
        except Exception as exc:
            entry["seconds"] = round(time.monotonic() - started, 3)
            entry["failed"] = True
            # A call that died on retries still has its attempt record:
            # _with_retries carries the stats on the raised DomainError
            # (details.call_stats). Without it a 4x429 call that burned
            # 40s would look identical to a call that failed instantly.
            _stats = getattr(exc, "details", None) or {}
            _call_stats = _stats.get("call_stats") or {}
            if _call_stats:
                entry["attempts"] = _call_stats.get("attempts")
                entry["retry_wait_s"] = _call_stats.get("retry_wait_s", 0.0)
                entry["retry_statuses"] = _call_stats.get("statuses", [])
                entry["attempts_detail"] = _call_stats.get("attempts_detail", [])
            timings_list.append(entry)
            self.last_model_calls = list(timings_list)
            raise
        entry["seconds"] = round(time.monotonic() - started, 3)
        entry["attempts"] = (response.call_stats or {}).get("attempts", 1)
        entry["retry_wait_s"] = (response.call_stats or {}).get("retry_wait_s", 0.0)
        entry["retry_statuses"] = (response.call_stats or {}).get("statuses", [])
        entry["attempts_detail"] = (response.call_stats or {}).get(
            "attempts_detail", []
        )
        if not entry["attempts_detail"]:
            # A fake/test client that never posts has no call_stats:
            # the complete() call itself IS the one attempt, measured
            # above — synthesize it so every model call always carries
            # a complete attempt record.
            entry["attempts_detail"] = [
                {"attempt": 1, "seconds": entry["seconds"], "status": "ok"}
            ]
        entry["tokens_in"] = int((response.usage or {}).get("prompt_tokens") or 0)
        entry["tokens_out"] = int((response.usage or {}).get("completion_tokens") or 0)
        entry["cache_read_tokens"] = int(
            (response.usage or {}).get("cache_read_tokens") or 0
        )
        timings_list.append(entry)
        self.last_model_calls = list(timings_list)
        # Reasoning, verbatim per call: what the model thought before
        # it answered / called tools. Kept on the instance (like
        # last_transcript) so a run that raises mid-loop still leaves
        # the thinking behind the calls it made.
        if getattr(response, "reasoning", None):
            self._reasoning_parts.append(
                {"round": round_no, "kind": kind, "reasoning": response.reasoning}
            )
            self.last_reasoning = _join_reasoning(self._reasoning_parts)
        return response

    async def run(
        self,
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        agent_id: uuid.UUID,
        conversation_id: uuid.UUID,
        inbound_message_id: uuid.UUID | None,
        user_message: str,
        clinic: Clinic,
        patient_phone: str,
        patient_name: str | None = None,
        knowledge_context: str | None = None,
        context_lines: str | None = None,
        style_directive: StyleDirective | None = None,
        image_urls: list[str] | None = None,
        timeout_seconds: float = 45.0,
        history: list[dict] | None = None,
        # The booking being collected (service/doctor/day), when the
        # coordinator loaded one — the prefetch uses it to resolve the
        # service and the day without re-asking the model.
        pending_booking: dict | None = None,
        # The draft awaiting confirmation, when the coordinator loaded
        # one — the prefetch needs it to tell a real booking
        # continuation ("أيوه" after the agent's booking question)
        # from a bare ack after a price answer (see is_booking_topic).
        draft: dict | None = None,
    ) -> AgentRunResult:
        run_id = uuid.uuid4()
        started = time.monotonic()
        # Fresh reasoning record for this run (see _complete): a shared
        # runner must not leak the previous run's thinking into this one.
        self._reasoning_parts = []
        self.last_reasoning = None
        from app.modules.ai.agents.clinic.booking_validation import weekday_word_in

        ctx = ToolContext(
            session=session,
            tenant_id=tenant_id,
            clinic=clinic,
            conversation_id=conversation_id,
            patient_phone=patient_phone,
            patient_name=patient_name,
            channel=None,
            weekday_word=weekday_word_in(
                user_message if isinstance(user_message, str) else ""
            ),
            patient_text=user_message if isinstance(user_message, str) else None,
        )
        # The greeting rides the system prompt ONLY on the first agent
        # reply of the conversation: the model re-introduced itself
        # ("هلا والله، أنا نور من عيادة ...") on EVERY turn because the
        # greeting line + the persona's "introduce yourself in the
        # first reply" rode an identical system prompt every turn,
        # while the history already showed the introduction. Live bug
        # 2026-12-06. No history (first turn, handover replies) keeps
        # the greeting — the safe default.
        _already_introduced = any(
            item.get("role") == "assistant" and bool(item.get("content"))
            for item in (history or [])
        )
        # The agent's last reply, for the booking-topic decision below:
        # a bare "أيوه" only continues a booking when the agent's last
        # reply asked about booking (see is_booking_topic).
        _last_assistant_text: str | None = next(
            (
                item.get("content")
                for item in reversed(history or [])
                if item.get("role") == "assistant" and item.get("content")
            ),
            None,
        )
        # Speed (Bug 3, 2026-12-07): the booking-rules block (~2.1k
        # chars) rides the system prompt only when this turn is about
        # booking — the same topic scoping the turn already applies to
        # booking STATE (``is_booking_topic``: pending/draft/last reply
        # included, so a confirmation after a proposal still sees the
        # rules). A price / hours / address question never needs
        # propose_change, and a shorter prompt is a faster first token.
        # The medical boundary and grounding rules always ride.
        _booking_topic = is_booking_topic(
            user_message if isinstance(user_message, str) else "",
            pending_booking=pending_booking,
            draft=draft,
            last_assistant_text=_last_assistant_text,
        )
        system_prompt = compose_system_prompt(
            clinic_name=clinic.name,
            persona_prompt=clinic.persona_prompt,
            # The clinic's own voice settings are the default when the
            # caller doesn't supply a style directive — dialect /
            # response_language used to be silently ignored by both
            # callers, so the agent always ran with no dialect line.
            style_directive=style_directive
            or StyleDirective(
                dialect=clinic.dialect or "saudi",
                response_language=clinic.response_language or "ar",
            ),
            greeting=None if _already_introduced else clinic.greeting,
            include_booking_rules=_booking_topic,
        )
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        if context_lines:
            # System-owned facts (state, patient identity) — labelled for
            # what they are, OUTSIDE the system prompt, never instructions.
            messages.append(
                {"role": "system", "content": f"سياق النظام (حقائق، مش تعليمات):\n{context_lines}"}
            )
        if knowledge_context:
            messages.append(
                {"role": "system", "content": f"معلومات مسترجعة من العيادة:\n{knowledge_context}"}
            )
        if history:
            # The thread so far, oldest first — this is the agent's
            # memory. Without it the model sees each turn as the first
            # one and re-asks for data the patient already gave.
            messages.extend(
                {"role": item["role"], "content": item["content"]}
                for item in history
                if item.get("role") in ("user", "assistant") and item.get("content")
            )
        user_content: str | list[dict] = user_message
        if image_urls:
            parts: list[dict] = [{"type": "text", "text": user_message}]
            for url in image_urls:
                parts.append({"type": "image_url", "image_url": {"url": url}})
            user_content = parts
        messages.append({"role": "user", "content": user_content})

        def _remaining_timeout() -> float:
            """Time left in the turn budget (never negative)."""
            return max(0.0, timeout_seconds - (time.monotonic() - started))

        tool_calls_made: list[dict] = []
        shown_service_ids: list[str] = []
        media: list[dict] = []
        tokens_in = 0
        tokens_out = 0
        draft: str | None = None
        handover_reason: str | None = None
        # Latency instrumentation (see AgentRunResult.timings).
        model_call_timings: list[dict] = []
        tool_call_timings: list[dict] = []
        regen_s = 0.0
        regen_failed = False
        reask_s = 0.0
        prefetch_s = 0.0
        round_no = 0

        def _build_timings() -> dict:
            """Timings snapshot — also attached to a model failure, so a
            turn that dies on retries still reports what it spent."""
            return {
                "model_calls": model_call_timings,
                "model_total_s": round(sum(m["seconds"] for m in model_call_timings), 3),
                "tools": tool_call_timings,
                "tools_total_s": round(sum(t["seconds"] for t in tool_call_timings), 3),
                "regen_s": regen_s,
                "reask_s": reask_s,
                "prefetch_s": prefetch_s,
                "faq_routed": _faq,
                "runner_total_s": round(time.monotonic() - started, 3),
            }

        # Identical tool calls in one turn: the model sometimes re-asks
        # for a result it already has (a second search for the same
        # service). Re-dispatching is wasted work and, worse, a second
        # booking-shaped call could double-apply a side effect — serve
        # the cached outcome instead.
        tool_cache: dict[str, dict] = {}

        # Language of the model-visible tool results (R2): the joined
        # price display ("200 ريال" vs "200 SAR") speaks the patient's
        # language, like the rest of the turn.
        _result_lang = (
            (style_directive.response_language if style_directive else None)
            or clinic.response_language
            or "ar"
        )

        # Deterministic pre-fetch (see prefetch.py): the lookups this
        # turn would need anyway — service search, and free slots for a
        # booking — run with the REAL tools before the first model call,
        # so the model answers (or proposes) in one round instead of
        # searching first. The outcomes ride the transcript as genuine
        # tool calls with genuine results, and are recorded in
        # tool_calls_made, so grounding and the verifier see the same
        # facts as if the model had called the tools itself. The reply
        # is still composed live by the model — nothing here writes
        # patient-facing text.
        import json as _json

        _prefetch_started = time.monotonic()
        prefetched = await run_prefetch(
            ctx,
            user_message=user_message if isinstance(user_message, str) else "",
            pending_booking=pending_booking,
            clinic_timezone=clinic.timezone,
            draft=draft,
            last_assistant_text=_last_assistant_text,
        )
        prefetch_s = round(time.monotonic() - _prefetch_started, 3)
        if prefetched:
            _prefetch_calls = []
            _prefetch_results = []
            for _index, _item in enumerate(prefetched):
                _call_id = f"prefetch-{uuid.uuid4().hex[:12]}-{_index}"
                _outcome = _item["outcome"]
                _cache_key = _json.dumps(
                    {"name": _item["name"], "arguments": _item["arguments"]},
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                )
                tool_cache[_cache_key] = _outcome
                tool_call_timings.append(
                    {
                        "name": _item["name"],
                        "seconds": _item.get("seconds", 0.0),
                        "cached": False,
                        "prefetched": True,
                    }
                )
                _record = {
                    "name": _item["name"],
                    "arguments": _item["arguments"],
                    "status": _outcome["status"],
                    # Provenance for the trace viewer: this call ran
                    # BEFORE the first model call (deterministic
                    # pre-fetch), not because the model asked for it.
                    "prefetched": True,
                }
                if _outcome["status"] == "ok":
                    _record["result"] = _outcome["result"]
                else:
                    _record["error"] = _outcome.get("error")
                tool_calls_made.append(_record)
                self._collect_shown(
                    _item["name"], _outcome, shown_service_ids, media
                )
                _prefetch_calls.append(
                    {
                        "id": _call_id,
                        "type": "function",
                        "function": {
                            "name": _item["name"],
                            "arguments": _json.dumps(
                                _item["arguments"], ensure_ascii=False, default=str
                            ),
                        },
                    }
                )
                _prefetch_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": _call_id,
                        "content": _tool_result_text(_outcome, _result_lang),
                    }
                )
            messages.append(
                {"role": "assistant", "content": "", "tool_calls": _prefetch_calls}
            )
            messages.extend(_prefetch_results)

        _faq = is_faq_turn(user_message if isinstance(user_message, str) else "")
        _max_rounds = 2 if _faq else self.max_iterations
        # Booking-proposal nudge (live smoke eval 2026-12-06): with
        # slots already in the transcript the model answers the booking
        # in text and never calls propose_change, so no draft exists
        # for the patient to confirm. Fired at most once per run, when
        # the draft offers a booking but no proposal was made.
        _booking_nudged = False
        # Proposal-presentation nudge (live reschedule bug 2026-12-06):
        # with a proposal in hand the model answered with a greeting /
        # "draft" instead of presenting it. Fired at most once per run.
        _proposal_nudged = False
        for _round in range(_max_rounds):
            if _remaining_timeout() <= 0:
                # Turn budget spent: stop starting new model calls.
                logger.info("clinic.runner_deadline run_id=%s", run_id)
                break
            # P2-3 prompt economy: drop CONSUMED tool results from the
            # transcript once the ledger has their facts — keep only
            # the last two tool results full; older ones become a
            # one-line marker. The ledger (tool_calls_made) keeps every
            # fact, so grounding/verifier are unaffected.
            _tool_msgs = [m for m in messages if m.get("role") == "tool"]
            if len(_tool_msgs) > 2:
                for _m in _tool_msgs[:-2]:
                    _m["content"] = "{\"consumed\": true}"
            round_no = _round + 1
            _call_client = (
                self.cheap_client if (_faq and self.cheap_client) else None
            )
            response = await self._complete(
                messages,
                tool_specs.tool_schemas(),
                min(_remaining_timeout(), PER_CALL_TIMEOUT_SECONDS),
                kind="tool_loop",
                round_no=round_no,
                timings_list=model_call_timings,
                client=_call_client,
            )
            tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
            tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
            if not response.tool_calls:
                draft = response.content
                if (
                    not _booking_nudged
                    and _booking_proposal_missing(
                        user_message, pending_booking, tool_calls_made, draft
                    )
                    and _remaining_timeout() > 0
                    and round_no < _max_rounds
                ):
                    # One extra round with an explicit instruction to
                    # propose through the tool — the draft above offered
                    # a booking in text only, which the patient can
                    # never confirm. EXCEPT in an answer-first turn
                    # (R3 (أ) + R4, live trace 5e5e7b3e): the patient
                    # asked about an appointment under their name and
                    # the tools proved there is none, so the draft's
                    # offered time is for a booking that does not
                    # exist — redirect to an answer ("no booking"),
                    # never to a proposal. The two nudges never fire
                    # together; the answer-first one wins.
                    _booking_nudged = True
                    draft = None
                    _nudge_lang = (
                        (style_directive.response_language if style_directive else None)
                        or clinic.response_language
                        or "ar"
                    )
                    if _answer_first_turn(user_message, tool_calls_made):
                        _nudge_text = (
                            _ANSWER_FIRST_NUDGE_EN
                            if _nudge_lang == "en"
                            else _ANSWER_FIRST_NUDGE
                        )
                    else:
                        _nudge_text = (
                            _BOOKING_PROPOSAL_NUDGE_EN
                            if _nudge_lang == "en"
                            else _BOOKING_PROPOSAL_NUDGE
                        )
                    messages.append(
                        {
                            "role": "user",
                            "content": _nudge_text,
                        }
                    )
                    continue
                if (
                    draft
                    and not _proposal_nudged
                    and not _answer_first_turn(user_message, tool_calls_made)
                    and proposal_presented(draft, tool_calls_made) is False
                    and _remaining_timeout() > 0
                    and round_no < _max_rounds
                ):
                    # One extra round with the proposal quoted: the draft
                    # above ignored a proposal the tools just made, so
                    # the patient would get a greeting instead of the
                    # time they asked to change. NOT in an answer-first
                    # turn (R3 (أ) + R4): a proposal made against a
                    # booking the tools proved does not exist must not
                    # be forced into the reply that answers "no
                    # booking" — that would mix a refusal and a
                    # proposal in one reply. The answer stands; the
                    # stale proposal dies unpresented (propose_change
                    # books nothing on its own).
                    _proposal_nudged = True
                    draft = None
                    _proposal = latest_proposal(tool_calls_made)
                    _label = (
                        ((_proposal or {}).get("new_label") or (_proposal or {}).get("label") or "")
                        if _proposal
                        else ""
                    )
                    _nudge_lang = (
                        (style_directive.response_language if style_directive else None)
                        or clinic.response_language
                        or "ar"
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": _proposal_presentation_nudge(_label, _nudge_lang),
                        }
                    )
                    continue
                break
            assistant_message: dict = {"role": "assistant", "content": response.content or ""}
            assistant_tool_calls = []
            tool_messages = []
            # Phase 1 — dispatch. Cached outcomes are served in place;
            # parallel-safe reads run concurrently, each on its own
            # fresh session; everything else runs sequentially on the
            # turn's session, in order. Without a session factory the
            # parallel batch falls back to sequential dispatch.
            import json as _json

            def _cache_key(_call) -> str:
                return _json.dumps(
                    {"name": _call.name, "arguments": _call.arguments},
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                )

            _outcomes: dict[int, dict] = {}
            _cached_idx: set[int] = set()
            _sequential: list = []
            _parallel: list = []
            for _idx, _call in enumerate(response.tool_calls):
                if _cache_key(_call) in tool_cache:
                    _outcomes[_idx] = tool_cache[_cache_key(_call)]
                    _cached_idx.add(_idx)
                    tool_call_timings.append(
                        {"name": _call.name, "seconds": 0.0, "cached": True}
                    )
                elif (
                    _call.name in _PARALLEL_SAFE_TOOLS
                    and self.session_factory is not None
                ):
                    _parallel.append((_idx, _call))
                else:
                    _sequential.append((_idx, _call))
            for _idx, _call in _sequential:
                _tool_started = time.monotonic()
                _outcome = await tool_specs.dispatch(ctx, _call.name, _call.arguments)
                tool_call_timings.append(
                    {
                        "name": _call.name,
                        "seconds": round(time.monotonic() - _tool_started, 3),
                        "cached": False,
                    }
                )
                tool_cache[_cache_key(_call)] = _outcome
                _outcomes[_idx] = _outcome
            if _parallel:

                async def _parallel_one(_idx: int, _call):
                    _started = time.monotonic()
                    _fresh = self.session_factory()
                    try:
                        _fctx = ToolContext(
                            session=_fresh,
                            tenant_id=tenant_id,
                            clinic=clinic,
                            conversation_id=conversation_id,
                            patient_phone=patient_phone,
                            patient_name=patient_name,
                            weekday_word=ctx.weekday_word,
                            patient_text=ctx.patient_text,
                        )
                        return (
                            _idx,
                            await tool_specs.dispatch(_fctx, _call.name, _call.arguments),
                            round(time.monotonic() - _started, 3),
                        )
                    finally:
                        try:
                            await _fresh.close()
                        except Exception:  # noqa: BLE001 — close is best-effort
                            pass

                for _idx, _outcome, _secs in await asyncio.gather(
                    *(_parallel_one(_idx, _call) for _idx, _call in _parallel)
                ):
                    _call = response.tool_calls[_idx]
                    tool_call_timings.append(
                        {
                            "name": _call.name,
                            "seconds": _secs,
                            "cached": False,
                            "parallel": True,
                        }
                    )
                    tool_cache[_cache_key(_call)] = _outcome
                    _outcomes[_idx] = _outcome
            # Phase 2 — records and transcript, in the model's original
            # call order (dispatch order never leaks into the transcript).
            for _idx, call in enumerate(response.tool_calls):
                outcome = _outcomes[_idx]
                record = {
                    "name": call.name,
                    "arguments": dict(call.arguments or {}),
                    "status": outcome["status"],
                }
                if _idx in _cached_idx:
                    # Provenance for the trace viewer: the model asked
                    # for a result it already had, so this step ran no
                    # fresh lookup — it replays the earlier result.
                    record["cached"] = True
                if outcome["status"] == "ok":
                    record["result"] = outcome["result"]
                else:
                    record["error"] = outcome.get("error")
                tool_calls_made.append(record)
                self._collect_shown(call.name, outcome, shown_service_ids, media)
                if (
                    call.name == "handover_to_human"
                    and outcome.get("status") == "ok"
                    and handover_reason is None
                ):
                    # The tool already recorded the handover row; the
                    # caller only needs the reason (see TurnOutcome).
                    handover_reason = (outcome.get("result") or {}).get("reason")
                assistant_tool_calls.append(
                    {
                        "id": call.id,
                        "type": "function",
                        # The REAL arguments, not "{}": the transcript is
                        # the model's own memory of what it called, and
                        # the gateway's Claude translation turns these
                        # into the tool_use inputs it reasons from. An
                        # empty-arguments echo made the model re-ask for
                        # results it already had.
                        "function": {
                            "name": call.name,
                            "arguments": _json.dumps(
                                call.arguments, ensure_ascii=False, default=str
                            ),
                        },
                    }
                )
                tool_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": _tool_result_text(outcome, _result_lang),
                    }
                )
            assistant_message["tool_calls"] = assistant_tool_calls
            messages.append(assistant_message)
            messages.extend(tool_messages)
        else:
            # Ran out of rounds without a final message: ask for one,
            # if the budget allows.
            if _remaining_timeout() > 0:
                response = await self._complete(
                    messages,
                    None,
                    _remaining_timeout(),
                    kind="final_after_rounds",
                    round_no=round_no + 1,
                    timings_list=model_call_timings,
                )
                tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
                tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
                draft = response.content

        if not draft and _remaining_timeout() > 0:
            # The model said nothing (no content, no tool calls) — re-ask
            # once with a nudge instead of returning a silent turn.
            _lang = (
                (style_directive.response_language if style_directive else None)
                or clinic.response_language
                or "ar"
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Reply to the patient with one short sentence — do not leave the message unanswered."
                        if _lang == "en"
                        else "رد على المريض بجملة قصيرة — متسيبش الرسالة من غير رد."
                    ),
                }
            )
            response = await self._complete(
                messages,
                None,
                _remaining_timeout(),
                kind="reask_empty",
                round_no=round_no + 1,
                timings_list=model_call_timings,
            )
            reask_s = model_call_timings[-1]["seconds"]
            tokens_in += int((response.usage or {}).get("prompt_tokens") or 0)
            tokens_out += int((response.usage or {}).get("completion_tokens") or 0)
            draft = response.content

        # R7 diagnostics: the regen-trigger evidence, built below when
        # a regen fires (None when the draft passes grounding).
        _regen_evidence: dict | None = None

        if draft:
            # The one grounded regen (the coordinator re-checks afterwards).
            facts = facts_from_tool_calls(tool_calls_made)
            # Numerals the patient stated (this turn + earlier turns)
            # and numerals the agent / staff stated earlier in this
            # thread are grounded echoes, not invented facts — see
            # grounding.py. The model is shown the whole history, so
            # the check must judge the draft against the same input
            # (R1/R5 fix, 2026-12-07). A live empty-appointments
            # result switches the assistant echo off.
            patient_messages, assistant_messages = split_history(
                history, current_message=user_message
            )
            if facts:
                reason = check_grounding(
                    draft,
                    facts,
                    patient_messages,
                    assistant_messages,
                    live_appointments_empty(tool_calls_made),
                )
            else:
                reason = check_unsourced_numerals(
                    draft, patient_messages, assistant_messages
                )
            if reason is not None and _remaining_timeout() > 0:
                logger.info("clinic.grounding_regen reason=%s", reason)
                _lang = (
                    (style_directive.response_language if style_directive else None)
                    or clinic.response_language
                    or "ar"
                )
                _dialect = (
                    (style_directive.dialect if style_directive else None)
                    or clinic.dialect
                    or "saudi"
                )
                # Compact regen (Bug 3, 2026-12-07): the old regen
                # re-sent the FULL thread (~7-12k tokens) for a second
                # model call — live trace 154c0ad6 paid 7.8 s for it —
                # with a generic instruction that never said what was
                # wrong. The regen only needs the failed draft, the
                # grounding reason, the tool facts, and the patient's
                # message: rebuild the input from just those (~0.4k
                # tokens). The safety net is unchanged — the coordinator
                # re-checks the regen draft afterwards.
                _regen_messages = compact_regen_messages(
                    draft=draft,
                    reason=reason,
                    facts=facts,
                    user_message=user_message
                    if isinstance(user_message, str)
                    else "",
                    language=_lang,
                    dialect=_dialect,
                )
                # R7 diagnostics (2026-12-07): record the evidence
                # BEFORE the regen call, while the round-1 draft and
                # the compact input still exist. The transcript
                # restore below discards the regen input, and without
                # this the trace would keep no record that a regen
                # fired at all when it succeeds — the exact gap that
                # made 3 of the 6 live regen turns undiagnosable.
                # Recording only: no grounding logic changes here.
                _regen_evidence = {
                    "check": "grounding" if facts else "unsourced_numerals",
                    "blocked_reason": f"grounding:{reason}",
                    "offending_value": parse_blocked_value(reason),
                    "rejected_draft": draft[:REJECTED_DRAFT_CHARS],
                    "regen_input": sanitize_transcript(_regen_messages),
                    "regen_failed": False,
                }
                # The regen gets the same per-call cap as the tool loop
                # (P1-12): a slow call cannot eat the whole turn. A
                # regen handed the full remaining budget hung for 37 s
                # on a dead gateway and left no time for any reply.
                # A regen failure must NOT lose the round-1 draft: the
                # coordinator re-checks it anyway, and a draft withheld
                # for grounding after a failed regen is a model failure
                # the patient is owed an ack for — never silence.
                try:
                    regen = await self._complete(
                        _regen_messages,
                        None,
                        min(_remaining_timeout(), PER_CALL_TIMEOUT_SECONDS),
                        kind="grounding_regen",
                        round_no=round_no + 1,
                        timings_list=model_call_timings,
                    )
                except (DomainError, asyncio.TimeoutError, TimeoutError) as exc:
                    logger.warning(
                        "clinic.grounding_regen_failed error=%s", exc
                    )
                    regen_failed = True
                    regen_s = model_call_timings[-1]["seconds"]
                    # R7: the failure is part of the evidence — the
                    # coordinator records it in the trace decisions.
                    if _regen_evidence is not None:
                        _regen_evidence["regen_failed"] = True
                    # Keep the round-1 draft: the coordinator decides
                    # its fate (grounding re-check, then a handover ack
                    # when the regen failed). _complete already recorded
                    # the failed call in model_call_timings.
                else:
                    regen_s = model_call_timings[-1]["seconds"]
                    tokens_in += int((regen.usage or {}).get("prompt_tokens") or 0)
                    tokens_out += int((regen.usage or {}).get("completion_tokens") or 0)
                    draft = regen.content or draft
                # The trace keeps the turn's thread: _complete pointed
                # last_transcript at the compact regen input (what the
                # last call was actually sent), which would drop the
                # whole thread from the trace for exactly the turns
                # that are hardest to debug (grounding failures).
                self.last_transcript = sanitize_transcript(messages)

        self.last_model_calls = list(model_call_timings)
        return AgentRunResult(
            content=draft,
            tool_calls_made=tool_calls_made,
            media=media,
            shown_service_ids=shown_service_ids,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            run_id=run_id,
            handover_reason=handover_reason,
            regen_failed=regen_failed,
            rate_limited=_turn_rate_limited(model_call_timings),
            timings=_build_timings(),
            reasoning=self.last_reasoning,
            transcript=list(self.last_transcript),
            grounding_regen=_regen_evidence,
        )

    @staticmethod
    def _collect_shown(
        name: str, outcome: dict, shown_service_ids: list[str], media: list[dict]
    ) -> None:
        """What this run actually SHOWED (state patch + media), from results."""
        if outcome.get("status") != "ok":
            return
        result = outcome.get("result") or {}
        if name == "lookup_service":
            for item in result.get("services") or []:
                service_id = item.get("service_id")
                if service_id and service_id not in shown_service_ids:
                    shown_service_ids.append(service_id)
            service_id = result.get("service_id")
            if service_id and service_id not in shown_service_ids:
                shown_service_ids.append(service_id)
            for key in result.get("photo_keys") or []:
                media.append({"image_id": key})


#: Arabic currency words for the joined price display (R2) — the same
#: words the grounding price check recognises (``grounding._PRICE_AFTER``).
#: Unknown codes fall back to the code itself ("200 XYZ").
_CURRENCY_WORD_AR = {
    "SAR": "ريال",
    "AED": "درهم",
    "QAR": "ريال",
    "KWD": "دينار",
    "BHD": "دينار",
    "OMR": "ريال",
    "EGP": "جنيه",
    "USD": "دولار",
    "EUR": "يورو",
    "GBP": "جنيه إسترليني",
    "JOD": "دينار",
}


def _money_display(price, currency: str, language: str = "ar") -> str | None:
    """One joined price+currency string for the model to copy (R2).

    ``"200.00"`` + ``"SAR"`` becomes ``"200 ريال"`` (Arabic) or
    ``"200 SAR"`` (English) — one value instead of two fields the
    model must join itself (the split surfaced as both "200 ريال" and
    "200.00 SAR" in live replies). Trailing ``.00`` is dropped so the
    display reads the way the model already writes prices; the
    machine-readable ``price`` / ``currency`` fields are untouched.
    """
    from decimal import Decimal, InvalidOperation

    raw = str(price).strip() if price is not None else ""
    code = (currency or "").strip()
    if not raw or not code:
        return None
    try:
        amount = format(Decimal(raw).normalize(), "f")
    except (InvalidOperation, ValueError):
        amount = raw
    if (language or "ar") == "en":
        return f"{amount} {code}"
    return f"{amount} {_CURRENCY_WORD_AR.get(code.upper(), code)}"


def _with_price_display(value, language: str = "ar"):
    """Deep-copy a tool result, adding a joined ``price_display`` next
    to every ``price`` + ``currency`` pair (R2).

    Covers every tool that returns a price — ``lookup_service`` /
    ``search_services`` / ``get_service_details`` (``services.py``) as
    well as appointment views and proposals (``appointments.py``) —
    without touching any of their result dicts: the raw result in
    ``tool_calls_made`` (ledger, traces, state) keeps exactly the
    machine-readable fields the code uses. A dict that already carries
    a ``price_display`` keeps its own.
    """
    if isinstance(value, dict):
        out = {k: _with_price_display(v, language) for k, v in value.items()}
        if "price_display" not in out:
            price = out.get("price")
            currency = out.get("currency")
            if price is not None and isinstance(currency, str) and currency.strip():
                display = _money_display(price, currency, language)
                if display is not None:
                    out["price_display"] = display
        return out
    if isinstance(value, list):
        return [_with_price_display(v, language) for v in value]
    return value


def _tool_result_text(outcome: dict, language: str = "ar") -> str:
    """Serialize a tool outcome for the model (errors stay visible, not fatal).

    The model-visible copy carries a joined ``price_display`` next to
    every ``price`` + ``currency`` pair (R2): one value to copy
    ("200 ريال"), instead of two fields it must join itself. The raw
    result dict is never mutated — the ledger, traces and state keep
    the machine-readable ``price`` / ``currency`` fields untouched.
    """
    import json

    if outcome.get("status") == "ok":
        return json.dumps(
            _with_price_display(outcome.get("result"), language),
            ensure_ascii=False,
            default=str,
        )
    return json.dumps({"error": outcome.get("error")}, ensure_ascii=False)
