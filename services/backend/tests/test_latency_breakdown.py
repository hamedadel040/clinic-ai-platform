"""Latency breakdown + reasoning capture tests.

Every turn must carry a millisecond end-to-end latency breakdown
(inbound -> reply committed), a budget verdict (ok / over_30s /
over_60s / unknown), and the model's verbatim reasoning when the
provider returned it — stored on the trace row, not just in memory.
A slow turn (inbound 35s ago) must record over_30s; a fast turn ok;
a turn with no inbound timestamp is unknown. Nothing here hits the
network: the model is a fake client, and the retry test patches the
backoff to milliseconds.
"""

import unittest
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.modules.ai.agents.clinic.llm import (
    EnvModelClient,
    ModelResponse,
    ToolCall,
    _RetryableModelError,
    _with_retries,
    _anthropic_response_to_model,
)
from app.modules.ai.agents.clinic.models import AgentTrace
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.turn import (
    TurnInput,
    build_latency_breakdown,
    latency_budget_status,
    run_clinic_turn,
)
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


class FakeClient:
    """Model client: one tool round, then a draft (optionally reasoning)."""

    model = "test/fake-model-1"

    def __init__(self, *, tool_rounds: int = 1, reasoning: str | None = None):
        self.tool_rounds = tool_rounds
        self.reasoning = reasoning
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
            reasoning=self.reasoning,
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


async def _traces(session, tenant_id=TENANT_ID):
    return (await session.execute(
        select(AgentTrace).where(AgentTrace.tenant_id == tenant_id)
    )).scalars().all()


class TestLatencyBudget(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_slow_turn_records_over_30s_budget(self):
        # The inbound arrived 35s ago (a long drain wait): the turn
        # itself is instant, but the end-to-end reply is over budget.
        inbound_at = datetime.now(UTC) - timedelta(seconds=35)
        runner = SimpleRunner(client=FakeClient(tool_rounds=1))
        outcome = await run_clinic_turn(
            self.session,
            _input(inbound_created_at=inbound_at),
            runner=runner,
        )
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        self.assertEqual(outcome.budget_status, "over_30s")
        self.assertGreaterEqual(outcome.total_latency_ms, 35000)
        self.assertLess(outcome.total_latency_ms, 60000)
        breakdown = outcome.latency_breakdown
        self.assertEqual(breakdown["budget_status"], "over_30s")
        self.assertEqual(breakdown["total_latency_ms"], outcome.total_latency_ms)
        # The queue/drain wait dominates: the turn itself was instant.
        self.assertGreaterEqual(breakdown["queue_wait_ms"], 35000)
        self.assertLess(breakdown["turn_total_ms"], 5000)
        self.assertIn("stages_ms", breakdown)
        self.assertIn("model_calls", breakdown)
        self.assertIn("tools", breakdown)
        # The verdict is visible in the trace decisions, too.
        self.assertEqual(outcome.trace["decisions"]["latency_budget"], "over_30s")
        # And it is stored on the trace row.
        rows = await _traces(self.session)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.budget_status, "over_30s")
        self.assertEqual(row.total_latency_ms, outcome.total_latency_ms)
        self.assertEqual(row.latency_breakdown["budget_status"], "over_30s")
        self.assertGreaterEqual(row.latency_breakdown["queue_wait_ms"], 35000)

    async def test_very_slow_turn_records_over_60s_budget(self):
        inbound_at = datetime.now(UTC) - timedelta(seconds=65)
        runner = SimpleRunner(client=FakeClient(tool_rounds=1))
        outcome = await run_clinic_turn(
            self.session,
            _input(inbound_created_at=inbound_at),
            runner=runner,
        )
        self.assertEqual(outcome.budget_status, "over_60s")
        self.assertGreaterEqual(outcome.total_latency_ms, 65000)
        self.assertEqual(
            outcome.latency_breakdown["budget_status"], "over_60s"
        )
        rows = await _traces(self.session)
        self.assertEqual(rows[0].budget_status, "over_60s")

    async def test_fast_turn_records_ok_budget(self):
        inbound_at = datetime.now(UTC)
        runner = SimpleRunner(client=FakeClient(tool_rounds=1))
        outcome = await run_clinic_turn(
            self.session,
            _input(inbound_created_at=inbound_at),
            runner=runner,
        )
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        self.assertEqual(outcome.budget_status, "ok")
        self.assertLess(outcome.total_latency_ms, 30000)
        breakdown = outcome.latency_breakdown
        self.assertEqual(breakdown["budget_status"], "ok")
        # The breakdown names every stage the turn actually ran.
        self.assertIn("runner", breakdown["stages_ms"])
        self.assertIn("grounding", breakdown["stages_ms"])
        self.assertIn("verifier", breakdown["stages_ms"])
        # The runner's model calls are in ms, with attempt detail.
        self.assertEqual(len(breakdown["model_calls"]), 2)
        for call in breakdown["model_calls"]:
            self.assertIn("ms", call)
            self.assertGreaterEqual(call["ms"], 0)
            self.assertEqual(call["attempts"], 1)
            self.assertEqual(call["attempts_detail"][0]["status"], "ok")
        self.assertGreaterEqual(breakdown["model_total_ms"], 0)
        self.assertGreaterEqual(breakdown["tools_total_ms"], 0)
        rows = await _traces(self.session)
        self.assertEqual(rows[0].budget_status, "ok")
        self.assertEqual(rows[0].total_latency_ms, outcome.total_latency_ms)

    async def test_no_inbound_timestamp_is_unknown_budget(self):
        # Simulator / chat-API turns carry no stored inbound: the total
        # cannot be judged, so the verdict is unknown — never a false ok.
        runner = SimpleRunner(client=FakeClient(tool_rounds=1))
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertIsNone(outcome.total_latency_ms)
        self.assertEqual(outcome.budget_status, "unknown")
        self.assertIsNone(outcome.latency_breakdown["total_latency_ms"])
        self.assertIsNone(outcome.latency_breakdown["queue_wait_ms"])
        self.assertGreaterEqual(
            outcome.latency_breakdown["turn_total_ms"], 0
        )
        rows = await _traces(self.session)
        self.assertEqual(rows[0].budget_status, "unknown")
        self.assertIsNone(rows[0].total_latency_ms)

    def test_budget_thresholds(self):
        self.assertEqual(latency_budget_status(None), "unknown")
        self.assertEqual(latency_budget_status(0), "ok")
        self.assertEqual(latency_budget_status(30000), "ok")
        self.assertEqual(latency_budget_status(30001), "over_30s")
        self.assertEqual(latency_budget_status(60000), "over_30s")
        self.assertEqual(latency_budget_status(60001), "over_60s")

    def test_build_breakdown_without_runner(self):
        # A turn that never reached the model (medical gate) still gets
        # a well-formed breakdown — no runner key, no crash.
        now = datetime.now(UTC)
        breakdown, total_ms, budget = build_latency_breakdown(
            inbound_created_at=now - timedelta(seconds=5),
            turn_started_at=now - timedelta(seconds=2),
            reply_committed_at=now,
            timings={"total_s": 0.5, "medical_gate_s": 0.1},
        )
        self.assertEqual(total_ms, 5000)
        self.assertEqual(budget, "ok")
        self.assertEqual(breakdown["queue_wait_ms"], 3000)
        self.assertEqual(breakdown["turn_total_ms"], 500)
        self.assertEqual(breakdown["model_calls"], [])
        self.assertEqual(breakdown["tools"], [])


class TestReasoningCapture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_reasoning_captured_on_trace(self):
        # The model returned thinking with its draft: the turn's
        # reasoning and the stored trace row must both carry it verbatim.
        thinking = "المريض سأل عن سعر التنظيف؛ السعر من lookup_service هو 200."
        runner = SimpleRunner(
            client=FakeClient(tool_rounds=1, reasoning=thinking)
        )
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        self.assertIsNotNone(outcome.reasoning)
        self.assertIn(thinking, outcome.reasoning)
        self.assertIn("round 2", outcome.reasoning)
        rows = await _traces(self.session)
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0].reasoning)
        self.assertIn(thinking, rows[0].reasoning)

    async def test_no_reasoning_is_none_not_empty(self):
        runner = SimpleRunner(client=FakeClient(tool_rounds=1))
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertIsNone(outcome.reasoning)
        rows = await _traces(self.session)
        self.assertIsNone(rows[0].reasoning)

    async def test_env_client_parses_reasoning_content(self):
        # The OpenAI-compatible path: Qwen3-style reasoning_content on
        # the choice message is captured verbatim, without changing the
        # request or the reply.
        client = EnvModelClient(
            base_url="https://example.invalid",
            api_key="test-key",
            model="test/model",
        )

        async def fake_post(payload, *, timeout):
            return {
                "choices": [
                    {
                        "message": {
                            "content": "تنظيف الأسنان بـ 200 ريال",
                            "reasoning_content": "check the price from lookup_service",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        client._post_once = fake_post
        resp = await client.complete([{"role": "user", "content": "بكام؟"}])
        self.assertEqual(resp.content, "تنظيف الأسنان بـ 200 ريال")
        self.assertEqual(resp.reasoning, "check the price from lookup_service")

    def test_anthropic_thinking_blocks_captured(self):
        resp = _anthropic_response_to_model(
            {
                "content": [
                    {"type": "thinking", "thinking": "the user asked for a price"},
                    {"type": "text", "text": "cleaning is 200 SAR"},
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        )
        self.assertEqual(resp.content, "cleaning is 200 SAR")
        self.assertEqual(resp.reasoning, "the user asked for a price")


class TestRetryAttemptDetail(unittest.IsolatedAsyncioTestCase):
    async def test_each_attempt_gets_its_own_latency_and_status(self):
        attempts = {"n": 0}

        async def flaky(timeout):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise _RetryableModelError(
                    "model call failed: HTTP 429", status_code=429
                )
            return {"choices": [{"message": {"content": "ok"}}]}

        import app.modules.ai.agents.clinic.llm as llm_mod

        real_backoff = llm_mod._RETRY_BACKOFF_SECONDS
        llm_mod._RETRY_BACKOFF_SECONDS = (0.01, 0.01, 0.01)
        try:
            data, stats = await _with_retries(flaky, timeout=10.0)
        finally:
            llm_mod._RETRY_BACKOFF_SECONDS = real_backoff
        self.assertEqual(data["choices"][0]["message"]["content"], "ok")
        self.assertEqual(stats["attempts"], 3)
        detail = stats["attempts_detail"]
        self.assertEqual(len(detail), 3)
        self.assertEqual([d["status"] for d in detail], [429, 429, "ok"])
        self.assertEqual([d["attempt"] for d in detail], [1, 2, 3])
        for d in detail:
            self.assertGreaterEqual(d["seconds"], 0.0)

    async def test_exhausted_retries_keep_attempts_detail_on_the_error(self):
        # All attempts 429: the raised error must still carry the
        # attempt record — otherwise a 4x429 call that burned 40s
        # looks identical to a call that failed instantly.
        async def always_429(timeout):
            raise _RetryableModelError(
                "model call failed: HTTP 429", status_code=429
            )

        import app.modules.ai.agents.clinic.llm as llm_mod
        from app.core.errors import DomainError

        real_backoff = llm_mod._RETRY_BACKOFF_SECONDS
        llm_mod._RETRY_BACKOFF_SECONDS = (0.01, 0.01, 0.01)
        try:
            with self.assertRaises(DomainError) as caught:
                await _with_retries(always_429, timeout=10.0)
        finally:
            llm_mod._RETRY_BACKOFF_SECONDS = real_backoff
        stats = caught.exception.details.get("call_stats") or {}
        self.assertEqual(stats.get("attempts"), 4)
        self.assertEqual(stats.get("statuses"), [429, 429, 429, 429])
        detail = stats.get("attempts_detail") or []
        self.assertEqual(len(detail), 4)
        self.assertTrue(all(d["status"] == 429 for d in detail))

    async def test_failed_model_call_entry_carries_attempts_detail(self):
        # End to end: a model call that dies on retries still leaves
        # its per-attempt record on the turn's model_calls.
        from app.core.errors import DomainError

        import app.modules.ai.agents.clinic.llm as llm_mod

        real_backoff = llm_mod._RETRY_BACKOFF_SECONDS
        llm_mod._RETRY_BACKOFF_SECONDS = (0.01, 0.01, 0.01)

        class Always429Client:
            async def complete(self, messages, tools=None, *, timeout=45.0):
                # Go through the real retry path so the stats are real.
                from app.modules.ai.agents.clinic.llm import _with_retries

                async def flaky(timeout):
                    raise _RetryableModelError(
                        "model call failed: HTTP 429", status_code=429
                    )

                await _with_retries(flaky, timeout=timeout)

        try:
            session = await make_session()
            await seed_clinic(session)
            runner = SimpleRunner(client=Always429Client())
            outcome = await run_clinic_turn(session, _input(), runner=runner)
        finally:
            llm_mod._RETRY_BACKOFF_SECONDS = real_backoff
            await session.close()
        self.assertEqual(outcome.blocked_reason, "model_error")
        calls = outcome.timings["runner"]["model_calls"]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["failed"])
        self.assertEqual(calls[0]["attempts"], 4)
        self.assertEqual(calls[0]["retry_statuses"], [429, 429, 429, 429])
        self.assertEqual(len(calls[0]["attempts_detail"]), 4)
        # And the breakdown carries the same detail in ms.
        self.assertEqual(
            len(outcome.latency_breakdown["model_calls"][0]["attempts_detail"]),
            4,
        )


if __name__ == "__main__":
    unittest.main()
