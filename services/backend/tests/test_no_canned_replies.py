"""No canned patient replies — Hamed's standing rule (2026-12-05),
with the narrow approved exception (2026-12-07, decisions 8.4 + 9.6).

Every ORDINARY reply the patient sees must be computed live by the
model: nothing canned, nothing pre-written, no fixed fallback line
reaching the patient. If the model call fails or returns empty, the
turn retries once inside the deadline and then hands over to a human.

The exception, approved by Hamed: SYSTEM SAFETY MESSAGES ONLY are
fixed, pre-verified text — the handover acknowledgement
(``handover_reply.HANDOVER_ACK_TEXT``) and the safe message sent when
a check blocks a reply (``SAFE_BLOCKED_MESSAGE``). Safety content
comes from those fixed strings, never from the model, because a
model-generated safety message that the verifier then blocks (live
trace b83f0938) leaves the patient hearing nothing.

These tests pin the rule at three levels: the old ack strings are gone
from the backend source, the model-failure paths hand over with the
fixed technical ack (never silence), and the handover-reply verifier
still covers every kind (including English).
"""

import pathlib
import unittest
import uuid

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.runner import AgentRunResult
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from app.modules.ai.agents.clinic.verify import handover_reply_ok
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)
from tests.test_clinic_turn import FakeRunner

#: The deleted hardcoded replies — none of these strings may appear in
#: patient-facing backend code anymore.
DELETED_ACK_STRINGS = (
    "سؤالك ده محتاج حد من الفريق يرد عليه",
    "دي حالة طارئة — اتصل بالإسعاف فورًا",
    "الفريق مش متاح دلوقتي، بس سجّلت رسالتك",
    "وصلتني الصورة، وحوّلتها لفريق العمل",
    "وصلتني الصورة، وحوّلتها لفريق العيادة",
    "حصلت مشكلة مؤقتة في الاتصال",
    "البوت موقوف على المحادثة دي",
)


class TestNoCannedReplies(unittest.TestCase):
    def test_deleted_ack_strings_absent_from_backend_source(self):
        backend = pathlib.Path(__file__).resolve().parent.parent / "app"
        offenders = []
        for path in sorted(backend.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for canned in DELETED_ACK_STRINGS:
                if canned in text:
                    offenders.append(f"{path.relative_to(backend)}: {canned!r}")
        self.assertEqual([], offenders, "\n".join(offenders))

    def test_ack_constants_no_longer_exist(self):
        from app.modules.ai.agents.clinic import image_gate, medical

        for name in (
            "MEDICAL_QUESTION_ACK",
            "EMERGENCY_ACK",
            "OUTSIDE_HOURS_HANDOVER_ACK",
        ):
            self.assertFalse(hasattr(medical, name), name)
        for name in ("SENSITIVE_IMAGE_ACK", "CLINICAL_PHOTO_ACK"):
            self.assertFalse(hasattr(image_gate, name), name)


class _CountingErrorRunner:
    """Runner whose model call always fails; counts attempts."""

    client = None
    calls = 0

    async def run(self, session, tenant_id, **kwargs):
        type(self).calls += 1
        raise DomainError("model call failed: HTTP 503")


class TestModelFailureHandsOverSilently(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        _CountingErrorRunner.calls = 0

    async def asyncTearDown(self):
        await self.session.close()

    def _input(self, **overrides):
        kwargs = {
            "tenant_id": TENANT_ID,
            "conversation_id": CONVERSATION_ID,
            "agent_id": AGENT_ID,
            "patient_phone": PATIENT_PHONE,
            "patient_name": "مريض الاختبار",
            "body": "بكام تنظيف الأسنان؟",
            "content_type": "text",
            "channel": "whatsapp",
        }
        kwargs.update(overrides)
        return TurnInput(**kwargs)

    async def test_model_error_retries_once_then_hands_over_with_fixed_ack(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        outcome = await run_clinic_turn(
            self.session, self._input(), runner=_CountingErrorRunner()
        )
        # One retry inside the deadline, then handover — the fixed
        # technical ack (decision 8.4) goes out: 2 model calls, zero
        # ack calls, never silence.
        self.assertEqual(_CountingErrorRunner.calls, 2)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.blocked_reason, "model_error")
        self.assertEqual(outcome.handover_reason, "policy")
        self.assertEqual(outcome.handover_note, "model_error")
        self.assertIsNotNone(outcome.handover_packet)

    async def test_empty_model_reply_gets_fixed_technical_ack(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        runner = FakeRunner(AgentRunResult(content=None))
        outcome = await run_clinic_turn(
            self.session, self._input(), runner=runner
        )
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.blocked_reason, "empty_reply")


class TestHandoverReplyChecker(unittest.TestCase):
    def test_every_kind_has_a_checker(self):
        # Saudi-flavoured compliant replies.
        self.assertTrue(
            handover_reply_ok(
                "emergency", "دي حالة طارئة — اتصل بالإسعاف فورًا."
            )
        )
        self.assertTrue(
            handover_reply_ok("medical", "حوّلت سؤالك للفريق وهيكملوا معاك.")
        )
        self.assertTrue(
            handover_reply_ok(
                "sensitive_image",
                "وصلتني الصورة، وحوّلتها لفريق العمل يتابعوا معاك فيها.",
            )
        )
        self.assertTrue(
            handover_reply_ok(
                "clinical_photo",
                "وصلتني الصورة، وحوّلتها لفريق العيادة — حد من الفريق هيكمل معاك.",
            )
        )

    def test_english_replies_checked_too(self):
        self.assertTrue(
            handover_reply_ok(
                "emergency",
                "This is an emergency — call emergency services right now.",
            )
        )
        self.assertTrue(
            handover_reply_ok(
                "medical",
                "I've passed your question to the team and they'll follow up with you.",
            )
        )
        self.assertFalse(
            handover_reply_ok("medical", "I'll get back to you shortly.")
        )

    def test_replies_with_medical_advice_always_fail(self):
        self.assertFalse(
            handover_reply_ok(
                "medical", "حوّلت سؤالك للفريق، وأنصحك بتناول مسكن مرتين في اليوم."
            )
        )


if __name__ == "__main__":
    unittest.main()
