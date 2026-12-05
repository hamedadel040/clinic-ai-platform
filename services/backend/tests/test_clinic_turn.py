"""Clinic turn tests — grounding withhold, image gate, model-not-configured.

The runner is faked (the real SimpleRunner needs a model client); the
coordinator's decisions are what's under test.
"""

import unittest
import uuid

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.llm import ModelNotConfigured
from app.modules.ai.agents.clinic.runner import AgentRunResult
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


class FakeRunner:
    """Stand-in for SimpleRunner: returns a canned result, records calls."""

    client = None

    def __init__(self, result: AgentRunResult):
        self._result = result
        self.calls = 0

    async def run(self, session, tenant_id, **kwargs):
        self.calls += 1
        return self._result


class FailingRunner:
    """Runner whose model client is not configured."""

    client = None

    async def run(self, session, tenant_id, **kwargs):
        raise ModelNotConfigured("no model")


class ModelErrorRunner:
    """Runner whose model call fails after retries (e.g. gateway 429)."""

    client = None

    async def run(self, session, tenant_id, **kwargs):
        raise DomainError("model call failed: HTTP 429")


def _input(**overrides):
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


class TestClinicTurn(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_grounded_reply_passes_through(self):
        runner = FakeRunner(
            AgentRunResult(
                content="تنظيف الأسنان بـ 200 ريال",
                tool_calls_made=[
                    {
                        "name": "search_services",
                        "status": "ok",
                        "result": {
                            "total_matches": 1,
                            "services": [
                                {"service_id": "x", "name": "تنظيف الأسنان", "price": "200"}
                            ],
                        },
                    }
                ],
                shown_service_ids=["x"],
            )
        )
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        self.assertEqual(outcome.grounding, "ok")
        self.assertIsNone(outcome.blocked_reason)

    async def test_ungrounded_reply_withheld_and_handed_over(self):
        runner = FakeRunner(
            AgentRunResult(
                content="تنظيف الأسنان بـ 999 ريال",
                tool_calls_made=[
                    {
                        "name": "search_services",
                        "status": "ok",
                        "result": {
                            "total_matches": 1,
                            "services": [
                                {"service_id": "x", "name": "تنظيف الأسنان", "price": "200"}
                            ],
                        },
                    }
                ],
            )
        )
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.grounding, "failed")
        self.assertTrue(outcome.blocked_reason.startswith("grounding:"))
        self.assertEqual(outcome.handover_reason, "policy")

    async def test_unsourced_numeral_with_no_tool_facts_withheld(self):
        runner = FakeRunner(
            AgentRunResult(
                content="بنقفل الساعة 10 بالليل",
                tool_calls_made=[],
            )
        )
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.grounding, "failed")

    async def test_clinical_photo_hands_over_medical_with_model_written_reply(self):
        from app.modules.ai.agents.clinic.llm import ModelResponse

        class ClinicalClient:
            async def complete(self, messages, tools=None, *, timeout=30.0):
                return ModelResponse(content="clinical_photo")

        # No canned ack: the gate asks the model to write the reply; the
        # reply is the model's own words, checked for receipt + team
        # follow-up and no diagnosis.
        runner = FakeRunner(
            AgentRunResult(
                content="وصلتني الصورة، وحوّلتها لفريق العيادة — حد من الفريق هيكمل معاك."
            )
        )
        runner.client = ClinicalClient()
        outcome = await run_clinic_turn(
            self.session,
            _input(
                body="ده اللي طالعلي",
                content_type="image",
                attachments=[("image/jpeg", "media/rash1")],
                image_urls={"media/rash1": "https://example.invalid/rash.jpg"},
            ),
            runner=runner,
        )
        self.assertEqual(runner.calls, 1)
        self.assertEqual(
            outcome.reply,
            "وصلتني الصورة، وحوّلتها لفريق العيادة — حد من الفريق هيكمل معاك.",
        )
        self.assertEqual(outcome.handover_reason, "medical")
        self.assertEqual(outcome.handover_note, "image:clinical_photo")

    async def test_no_clinic_configured_blocks(self):
        other_tenant = uuid.uuid4()
        outcome = await run_clinic_turn(
            self.session,
            _input(tenant_id=other_tenant),
            runner=FakeRunner(AgentRunResult(content="x")),
        )
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.blocked_reason, "no_clinic_configured")

    async def test_model_not_configured_blocks(self):
        outcome = await run_clinic_turn(
            self.session, _input(), runner=FailingRunner()
        )
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.blocked_reason, "model_not_configured")

    async def test_model_error_retries_then_hands_over_silently(self):
        # Standing rule: no canned "temporary problem" reply. A model
        # failure retries once inside the turn deadline, then hands over
        # with the failure recorded and NO patient reply — silence plus a
        # human beats a canned line.
        runner = ModelErrorRunner()
        outcome = await run_clinic_turn(
            self.session, _input(), runner=runner
        )
        self.assertEqual(outcome.blocked_reason, "model_error")
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.handover_reason, "policy")
        self.assertEqual(outcome.handover_note, "model_error")
        self.assertIsNotNone(outcome.handover_packet)

    async def test_empty_turn_short_circuits(self):
        # Anonymous empty turn: no text, no name line, no context at all.
        runner = FakeRunner(AgentRunResult(content="x"))
        outcome = await run_clinic_turn(
            self.session,
            _input(body="   ", content_type="text", patient_name=None),
            runner=runner,
        )
        self.assertIsNone(outcome.reply)
        self.assertEqual(outcome.blocked_reason, "empty_turn")
        self.assertEqual(runner.calls, 0)


class TestImageGate(unittest.IsolatedAsyncioTestCase):
    async def test_classifier_without_client_degrades_to_other(self):
        from app.modules.ai.agents.clinic.image_gate import ImageKind, classify_image_kind

        self.assertEqual(await classify_image_kind(None, "https://example.invalid/x.jpg"), ImageKind.OTHER)

    async def test_classifier_reads_closed_vocabulary(self):
        from app.modules.ai.agents.clinic.image_gate import ImageKind, classify_image_kind
        from app.modules.ai.agents.clinic.llm import ModelResponse

        class StubClient:
            async def complete(self, messages, tools=None, *, timeout=30.0):
                return ModelResponse(content="clinical_photo")

        self.assertEqual(
            await classify_image_kind(StubClient(), "https://example.invalid/x.jpg"),
            ImageKind.CLINICAL_PHOTO,
        )


if __name__ == "__main__":
    unittest.main()
