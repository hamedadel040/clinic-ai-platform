"""Latency instrumentation tests — every turn carries a timings breakdown.

The timings must be present and sane (non-negative, total >= any stage)
on every exit path: a normal model turn, a medical-gate turn (no model
call at all), and a retrying model call (attempts + wait recorded).
Nothing here hits the network.
"""

import asyncio
import unittest

from app.modules.ai.agents.clinic.llm import (
    ModelResponse,
    ToolCall,
    _RetryableModelError,
    _with_retries,
)
from app.modules.ai.agents.clinic.runner import AgentRunResult, SimpleRunner
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


class FakeClient:
    """Model client returning one tool round, then a draft."""

    def __init__(self, *, tool_rounds: int = 1):
        self.tool_rounds = tool_rounds
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls <= self.tool_rounds and tools:
            return ModelResponse(
                content=None,
                tool_calls=[
                    ToolCall(
                        id=f"call-{self.calls}",
                        name="lookup_service",
                        arguments={"query": "تنظيف"},
                    )
                ],
                usage={"prompt_tokens": 100, "completion_tokens": 20},
            )
        return ModelResponse(
            content="تنظيف الأسنان بـ 200 ريال",
            usage={"prompt_tokens": 120, "completion_tokens": 15},
        )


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


class TestLatencyTimings(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_model_turn_carries_runner_timings(self):
        runner = SimpleRunner(client=FakeClient(tool_rounds=1))
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        timings = outcome.timings
        self.assertIn("total_s", timings)
        self.assertGreaterEqual(timings["total_s"], 0.0)
        self.assertIn("runner", timings)
        model_calls = timings["runner"]["model_calls"]
        # One tool round + one draft round (the prefetch adds no model call).
        self.assertEqual(len(model_calls), 2)
        for call in model_calls:
            self.assertGreaterEqual(call["seconds"], 0.0)
            self.assertEqual(call["attempts"], 1)
            self.assertEqual(call["retry_wait_s"], 0.0)
        # Two tool entries: the prefetched search (real dispatch, before
        # round 1) and the model's own search for the same query, served
        # from the prefetch-seeded cache instead of re-dispatching.
        self.assertEqual(len(timings["runner"]["tools"]), 2)
        self.assertEqual(timings["runner"]["tools"][0]["name"], "lookup_service")
        self.assertTrue(timings["runner"]["tools"][0]["prefetched"])
        self.assertGreaterEqual(timings["runner"]["tools"][0]["seconds"], 0.0)
        self.assertTrue(timings["runner"]["tools"][1]["cached"])
        self.assertIn("prefetch_s", timings["runner"])
        self.assertGreaterEqual(timings["runner"]["prefetch_s"], 0.0)
        # Model dominates the runner; stages sum below the total.
        self.assertGreaterEqual(
            timings["total_s"], timings["runner"]["model_total_s"]
        )
        self.assertIn("runner_s", timings)
        self.assertIn("context_load_s", timings)
        self.assertIn("grounding_s", timings)
        self.assertIn("verifier_s", timings)

    async def test_medical_gate_turn_has_timings_without_model(self):
        # No runner at all: the medical gate answers before any model call.
        outcome = await run_clinic_turn(
            self.session,
            _input(body="ضرسي بيوجعني أعمل إيه؟"),
            runner=SimpleRunner(client=FakeClient()),
        )
        self.assertEqual(outcome.handover_reason, "medical")
        timings = outcome.timings
        self.assertIn("total_s", timings)
        self.assertGreaterEqual(timings["total_s"], 0.0)
        self.assertIn("medical_gate_s", timings)
        self.assertNotIn("runner", timings)

    async def test_retry_stats_record_attempts_and_wait(self):
        attempts = {"n": 0}

        async def flaky(timeout):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise _RetryableModelError(
                    "model call failed: HTTP 429", status_code=429
                )
            return {"choices": [{"message": {"content": "ok"}}]}

        # Patch the backoff so the test does not sleep for real.
        import app.modules.ai.agents.clinic.llm as llm_mod

        real_backoff = llm_mod._RETRY_BACKOFF_SECONDS
        llm_mod._RETRY_BACKOFF_SECONDS = (0.01, 0.01, 0.01)
        try:
            data, stats = await _with_retries(flaky, timeout=10.0)
        finally:
            llm_mod._RETRY_BACKOFF_SECONDS = real_backoff
        self.assertEqual(data["choices"][0]["message"]["content"], "ok")
        self.assertEqual(stats["attempts"], 3)
        self.assertEqual(stats["statuses"], [429, 429])
        self.assertGreater(stats["retry_wait_s"], 0.0)

    def test_model_response_defaults_are_zero(self):
        resp = ModelResponse(content="hi")
        self.assertEqual(resp.seconds, 0.0)
        self.assertEqual(resp.call_stats, {})

    async def test_failed_model_call_is_timed(self):
        # A model call that fails after retries must still leave its
        # seconds in the record (the sweep found 5 model_error turns
        # with runner seconds and zero model calls). Adopted from the
        # latency-probe branch (commit c568d39c).
        from app.core.errors import DomainError
        from app.modules.ai.agents.clinic.runner import SimpleRunner

        class ExplodingClient:
            async def complete(self, messages, tools=None, *, timeout=45.0):
                raise DomainError("model call failed: HTTP 429")

        runner = SimpleRunner(client=ExplodingClient())
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertEqual(outcome.blocked_reason, "model_error")
        calls = outcome.timings["runner"]["model_calls"]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["failed"])
        self.assertGreaterEqual(calls[0]["seconds"], 0.0)
        self.assertTrue(outcome.timings["runner"]["failed"])
        self.assertGreaterEqual(outcome.timings["runner_s"], 0.0)
        # And the failure hands over with the fixed technical ack
        # (decision 8.4) — never silence.
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "policy")

    async def test_empty_reply_reask_is_timed(self):
        class SilentThenHelpful(FakeClient):
            async def complete(self, messages, tools=None, *, timeout=45.0):
                self.calls += 1
                if self.calls == 1:
                    return ModelResponse(content=None, tool_calls=[])
                return ModelResponse(content="أهلًا بيك في العيادة")

        runner = SimpleRunner(client=SilentThenHelpful(tool_rounds=0))
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertEqual(outcome.reply, "أهلًا بيك في العيادة")
        kinds = [c["kind"] for c in outcome.timings["runner"]["model_calls"]]
        self.assertIn("reask_empty", kinds)
        # The fake client answers instantly, so the rounded duration can
        # legitimately be 0.0 — the point is the call is recorded at all.
        self.assertGreaterEqual(outcome.timings["runner"]["reask_s"], 0.0)


if __name__ == "__main__":
    unittest.main()
