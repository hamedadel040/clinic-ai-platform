"""Model-generated handover replies — no fixed templates.

Standing rule: every reply the patient sees is computed live by the
model. The handover gates (medical question, emergency, sensitive
image, clinical photo) used to return hardcoded ack strings; they now
ask the model to write the reply, in the clinic's dialect, under strict
rules carried in the prompt. The required safety content is checked in
code (``verify.handover_reply_ok`` + the full ``verify_reply`` gate) —
a reply that misses it is retried once, then the turn hands over with
NO patient reply rather than a canned line.

What is fixed here is instructions TO the model, never text FOR the
patient: the wording below is never sent to a patient, it only tells
the model what its reply must and must not contain.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.llm import ModelNotConfigured
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.ai.agents.clinic.verify import handover_reply_ok, verify_reply

logger = logging.getLogger(__name__)

#: Handover kinds the gates can ask the model to write a reply for.
HANDOVER_REPLY_KINDS = (
    "emergency",
    "medical",
    "sensitive_image",
    "clinical_photo",
    "technical",
    "voice_note",
)

#: Per-kind instructions to the model (Arabic / English). These are
#: prompt rules, not patient text: they state what the reply must and
#: must not contain, and the model phrases it in the clinic's dialect.
_HANDOVER_REPLY_RULES = {
    "emergency": {
        "ar": (
            "هذه رسالة تحويل طارئة. اكتب ردًا قصيرًا للمريض: يجب أن يقول الرد "
            "إن عليه الاتصال بالإسعاف فورًا، وألا يقدّم أي تشخيص أو نصيحة طبية "
            "أو تطمين، وأن يقول إن الفريق تم تنبيهه وسيتابع معه. اكتب الرد "
            "مباشرة بدون استدعاء أي أداة."
        ),
        "en": (
            "This is an emergency handover. Write a short reply to the "
            "patient: it must tell them to call emergency services "
            "immediately, must not offer any diagnosis, medical advice or "
            "reassurance, and must say the team has been alerted and will "
            "follow up. Write the reply directly without calling any tool."
        ),
    },
    "medical": {
        "ar": (
            "هذه رسالة تحويل إلى إنسان. اكتب ردًا قصيرًا للمريض: يجب أن يقول "
            "الرد إن سؤاله يحتاج أحدًا من الفريق وإنه تم تحويله للفريق "
            "وسيكملون معه، وألا يقدّم أي تشخيص أو نصيحة طبية أو تطمين. اكتب "
            "الرد مباشرة بدون استدعاء أي أداة."
        ),
        "en": (
            "This is a handover to a human. Write a short reply to the "
            "patient: it must say their question needs someone from the "
            "team, that it has been passed to the team and they will follow "
            "up, and it must not offer any diagnosis, medical advice or "
            "reassurance. Write the reply directly without calling any tool."
        ),
    },
    "sensitive_image": {
        "ar": (
            "المريض أرسل صورة (إثبات دفع أو شكوى) تحتاج إنسانًا. اكتب ردًا "
            "قصيرًا للمريض: يجب أن يقول الرد إن الصورة وصلت وإنها تم تحويلها "
            "لفريق العمل وسيتابعون معه فيها، وألا يؤكد أي تفاصيل مالية وألا "
            "يقدّم أي تشخيص. اكتب الرد مباشرة بدون استدعاء أي أداة."
        ),
        "en": (
            "The patient sent an image (a payment proof or a complaint) that "
            "needs a human. Write a short reply to the patient: it must say "
            "the image was received and passed to the team and they will "
            "follow up on it, and it must not confirm any money details or "
            "offer any diagnosis. Write the reply directly without calling "
            "any tool."
        ),
    },
    "clinical_photo": {
        "ar": (
            "المريض أرسل صورة طبية تحتاج إنسانًا. اكتب ردًا قصيرًا للمريض: "
            "يجب أن يقول الرد إن الصورة وصلت وإنها تم تحويلها لفريق العيادة "
            "وسيكمل معه أحد من الفريق، وألا يصف ما في الصورة كتشخيص وألا "
            "يقدّم أي نصيحة طبية أو تطمين. اكتب الرد مباشرة بدون استدعاء أي "
            "أداة."
        ),
        "en": (
            "The patient sent a clinical photo that needs a human. Write a "
            "short reply to the patient: it must say the image was received "
            "and passed to the clinic team and someone from the team will "
            "follow up, and it must not describe what is in the photo as a "
            "diagnosis or offer any medical advice or reassurance. Write the "
            "reply directly without calling any tool."
        ),
    },
    # P1-1 technical failures (model_error / empty_reply / voice-note /
    # budget-block): a model-written, verified ack — "connection issue,
    # the team will follow up" — never silence, never an invented
    # timeframe, never a canned line.
    # P1-1 voice notes: the patient sent audio — acknowledge receipt
    # and say the team will listen and follow up, never silence.
    "voice_note": {
        "ar": (
            "المريض أرسل رسالة صوتية. اكتب ردًا قصيرًا للمريض: يجب أن "
            "يقول الرد إن الرسالة الصوتية وصلت وإنها تم تحويلها لفريق "
            "العمل وسيسمعونها وسيتابعون معه، وألا يقدّم أي تشخيص أو "
            "نصيحة طبية. اكتب الرد مباشرة بدون استدعاء أي أداة."
        ),
        "en": (
            "The patient sent a voice note. Write a short reply to the "
            "patient: it must say the voice note was received and passed "
            "to the team, who will listen to it and follow up, and it must "
            "not offer any diagnosis or medical advice. Write the reply "
            "directly without calling any tool."
        ),
    },
    "technical": {
        "ar": (
            "حصلت مشكلة تقنية مؤقتة في الاتصال. اكتب ردًا قصيرًا للمريض: "
            "يجب أن يقول الرد إن فيه مشكلة تقنية وإن رسالته تم تحويلها "
            "لفريق العمل وسيتابعون معه، وألا يخترع وقتًا محددًا للرد وألا "
            "يقدّم أي تشخيص أو نصيحة طبية. اكتب الرد مباشرة بدون استدعاء "
            "أي أداة."
        ),
        "en": (
            "There is a temporary technical connection issue. Write a short "
            "reply to the patient: it must say there is a technical issue "
            "and that their message has been passed to the team and they "
            "will follow up, and it must not invent a specific reply time "
            "or offer any diagnosis or medical advice. Write the reply "
            "directly without calling any tool."
        ),
    },
}

#: Added to the rules when the team is outside working hours: the reply
#: must promise a callback at the start of working hours, without
#: inventing a specific time.
_OUTSIDE_HOURS_RULE = {
    "ar": (
        "الفريق غير متاح الآن لأنه خارج وقت العمل: قل للمريض إن رسالته تم "
        "تسجيلها وإن الفريق سيتصل به في بداية وقت العمل، بدون اختراع وقت محدد."
    ),
    "en": (
        "The team is not available right now because it is outside working "
        "hours: tell the patient their message has been recorded and the "
        "team will call them at the start of working hours, without "
        "inventing a specific time."
    ),
}

#: Two attempts at most: the first draft, one retry. After that the turn
#: hands over with no patient reply.
_MAX_ATTEMPTS = 2


def _reply_language(params, clinic: Clinic) -> str:
    """Effective reply language for the rules text: English only when the
    clinic answers in English, Arabic otherwise (including "auto")."""
    directive = params.style_directive
    language = (directive.response_language if directive else None) or (
        clinic.response_language or "ar"
    )
    return "en" if language == "en" else "ar"


async def generate_handover_reply(
    *,
    session: AsyncSession,
    runner,
    params,
    clinic: Clinic,
    kind: str,
    user_message: str,
    started: float,
    deadline_seconds: float,
) -> tuple[str | None, list[dict], int, int, str | None]:
    """Ask the model to write a handover reply for ``kind``.

    ``params`` is the turn's ``TurnInput`` (duck-typed here so this
    module never imports ``turn`` — ``turn`` imports this module).

    Returns ``(reply, tool_calls_made, tokens_in, tokens_out,
    failure_reason)`` — ``reply`` is None when no verified reply could
    be produced (model failure, empty draft, or a draft that missed the
    required safety content twice). ``failure_reason`` is None on
    success, else a ``blocked_reason`` value for the turn outcome
    (``model_error`` / ``model_not_configured`` / ``empty_reply`` /
    ``handover_reply_unverified`` / ``verifier:<reason>``). The caller
    records the handover either way; a None reply means the patient
    hears nothing from the agent and staff take the thread.
    """
    language = _reply_language(params, clinic)
    rules = _HANDOVER_REPLY_RULES[kind][language]
    try:
        from app.modules.ai.handover import is_within_business_hours

        outside_hours = not await is_within_business_hours(
            session, params.tenant_id, clinic_id=clinic.id
        )
    except Exception:  # noqa: BLE001 — hours check must not fail the turn
        outside_hours = False
    if outside_hours:
        rules = f"{rules} {_OUTSIDE_HOURS_RULE[language]}"

    clinic_phones = [
        str(p) for p in ((clinic.phones or []) if hasattr(clinic, "phones") else [])
    ] + ([clinic.phone] if getattr(clinic, "phone", None) else [])

    failure: str | None = "handover_reply_unavailable"
    for _attempt in range(_MAX_ATTEMPTS):
        if time.monotonic() - started >= deadline_seconds:
            break
        remaining = deadline_seconds - (time.monotonic() - started)
        try:
            # Hard bound: the runner only stops STARTING new calls at
            # the deadline — it cannot interrupt a call already in
            # flight. A hung client would otherwise outlast the ack
            # budget entirely (a permanently hanging client must still
            # end the turn). Cancel the ack run at the remaining budget.
            result = await asyncio.wait_for(
                runner.run(
                    session,
                    params.tenant_id,
                    agent_id=params.agent_id,
                    conversation_id=params.conversation_id,
                    inbound_message_id=params.inbound_message_id,
                    user_message=user_message,
                    clinic=clinic,
                    patient_phone=params.patient_phone,
                    patient_name=params.patient_name,
                    context_lines=rules,
                    style_directive=params.style_directive,
                    timeout_seconds=max(remaining, 1.0),
                ),
                timeout=max(remaining, 1.0),
            )
        except ModelNotConfigured:
            return None, [], 0, 0, "model_not_configured"
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("clinic.handover_reply_timeout")
            failure = "model_error"
            continue
        except DomainError as exc:
            logger.warning("clinic.handover_reply_model_error error=%s", exc)
            failure = "model_error"
            continue
        content = (result.content or "").strip() or None
        if content is None:
            failure = "empty_reply"
            continue
        if not handover_reply_ok(kind, content):
            failure = "handover_reply_unverified"
            continue
        verifier_reason = await verify_reply(
            session,
            tenant_id=params.tenant_id,
            clinic_id=clinic.id,
            patient_phone=params.patient_phone,
            reply=content,
            tool_calls_made=result.tool_calls_made,
            patient_messages=[user_message],
            clinic_phones=clinic_phones,
        )
        if verifier_reason is not None:
            failure = f"verifier:{verifier_reason}"
            continue
        return (
            content,
            result.tool_calls_made,
            result.tokens_in,
            result.tokens_out,
            None,
        )
    return None, [], 0, 0, failure


__all__ = ["HANDOVER_REPLY_KINDS", "generate_handover_reply"]
