"""Latency-fix tests — retries bounded by the turn budget, one pooled
HTTP client per turn, faithful tool-call transcript, partial timings
on model failure, and empty replies handing over to a human.

Nothing here hits the network. The live behaviour these pin (2026-12-05
baseline: price 28-56s, booking 15-66s, 7 of 9 turns hit a gateway 429
with a 20s Retry-After, 3 turns died model_error with no timings at
all, 2 ended empty_reply with the patient unanswered):
* a retry sleep is capped at the call's remaining budget — one call
  started with 5s left used to sleep 20s+20s and return after 48s;
* the model client reuses one keep-alive connection per turn instead
  of a fresh TLS handshake per POST;
* the transcript re-sends the model's real tool arguments (it used to
  echo "{}" — the gateway's Claude translation then saw empty inputs);
* a model failure still reports the timings of the calls it made;
* an empty reply after the one re-ask hands the thread to a human —
  never a canned line (every reply the patient sees is computed live
  by the model).
"""

import unittest
from unittest.mock import AsyncMock, patch

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.llm import (
    EnvModelClient,
    ModelResponse,
    ToolCall,
    _with_retries,
    _RetryableModelError,
)
from app.modules.ai.agents.clinic.runner import SimpleRunner
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


class _ScriptedAsyncClient:
    """httpx.AsyncClient stand-in serving scripted responses."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.posts = 0
        self.closed = 0

    async def post(self, url, headers=None, json=None):
        self.posts += 1
        return self._responses.pop(0)

    async def aclose(self):
        self.closed += 1


class TestRetryDeadlineCap(unittest.IsolatedAsyncioTestCase):
    async def test_retry_sleep_capped_by_remaining_budget(self):
        # A 429 with Retry-After 20s, but only 2s of budget left: the
        # sleep must be capped at the budget, not 20s.
        import httpx

        waits: list[float] = []
        timeouts_seen: list[float] = []

        async def flaky(timeout):
            timeouts_seen.append(timeout)
            raise _RetryableModelError("model call failed: HTTP 429", status_code=429, retry_after=20.0)

        with patch(
            "app.modules.ai.agents.clinic.llm.asyncio.sleep",
            new=AsyncMock(side_effect=lambda s: waits.append(s)),
        ):
            with self.assertRaises(DomainError):
                await _with_retries(flaky, timeout=2.0)
        # Slept at most the budget (2s), never the 20s Retry-After.
        self.assertTrue(waits)
        self.assertLessEqual(max(waits), 2.0)
        # ...and the next attempt got the shrunken timeout, not 2.0 again.
        self.assertLess(timeouts_seen[-1], timeouts_seen[0])

    async def test_retry_still_honors_retry_after_within_budget(self):
        attempts = {"n": 0}

        async def flaky(timeout):
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise _RetryableModelError(
                    "model call failed: HTTP 429", status_code=429, retry_after=1.0
                )
            return {"choices": [{"message": {"content": "ok"}}]}

        data, stats = await _with_retries(flaky, timeout=45.0)
        self.assertEqual(data["choices"][0]["message"]["content"], "ok")
        self.assertEqual(stats["attempts"], 2)
        self.assertEqual(stats["retry_wait_s"], 1.0)


class TestPooledHttpClient(unittest.IsolatedAsyncioTestCase):
    async def test_pooled_client_reused_across_calls(self):
        import httpx

        stub = _ScriptedAsyncClient(
            [
                httpx.Response(200, json={"choices": [{"message": {"content": "a", "tool_calls": None}}], "usage": {}}),
                httpx.Response(200, json={"choices": [{"message": {"content": "b", "tool_calls": None}}], "usage": {}}),
            ]
        )
        constructions = {"n": 0}

        def factory(*args, **kwargs):
            constructions["n"] += 1
            return stub

        with patch("app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory):
            client = EnvModelClient(
                base_url="https://example.invalid/v1", api_key="test", model="test-model"
            )
            first = await client.complete([{"role": "user", "content": "hi"}])
            second = await client.complete([{"role": "user", "content": "hi"}])
            await client.aclose()
        self.assertEqual(first.content, "a")
        self.assertEqual(second.content, "b")
        self.assertEqual(stub.posts, 2)
        # One pooled client for both calls — not a fresh TLS handshake
        # (fresh AsyncClient) per POST.
        self.assertEqual(constructions["n"], 1)
        self.assertEqual(stub.closed, 1)


class _CapturingClient:
    """Records every messages list it is called with."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.seen_messages.append(list(messages))
        return self._responses.pop(0)


class TestTranscriptFidelity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_assistant_tool_calls_carry_real_arguments(self):
        client = _CapturingClient(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(id="1", name="search_services", arguments={"query": "فينير"})
                    ]
                ),
                ModelResponse(content="الفينير متاح"),
            ]
        )
        runner = SimpleRunner(client=client)
        await runner.run(
            self.session,
            TENANT_ID,
            agent_id=AGENT_ID,
            conversation_id=CONVERSATION_ID,
            inbound_message_id=None,
            user_message="عايز فينير",
            clinic=self.seed["clinic"],
            patient_phone=PATIENT_PHONE,
        )
        # The second call's transcript re-sends the first round's tool
        # call with its REAL arguments — not "{}". (Two assistant
        # messages ride the transcript: the prefetch's fabricated one
        # and the model's own round-1 call — the model's is the last.)
        second = client.seen_messages[1]
        assistant = [m for m in second if m.get("role") == "assistant"]
        self.assertEqual(len(assistant), 2)
        call = assistant[-1]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "search_services")
        self.assertIn("فينير", call["function"]["arguments"])
        self.assertNotEqual(call["function"]["arguments"], "{}")


class TestPartialTimingsOnFailure(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_failed_second_call_still_reports_first(self):
        class FlakyClient:
            def __init__(self):
                self.calls = 0

            async def complete(self, messages, tools=None, *, timeout=45.0):
                self.calls += 1
                if self.calls == 1:
                    return ModelResponse(
                        tool_calls=[
                            ToolCall(id="1", name="search_services", arguments={"query": "فينير"})
                        ]
                    )
                raise DomainError("model call failed: HTTP 429")

        runner = SimpleRunner(client=FlakyClient())
        with self.assertRaises(DomainError) as ctx:
            await runner.run(
                self.session,
                TENANT_ID,
                agent_id=AGENT_ID,
                conversation_id=CONVERSATION_ID,
                inbound_message_id=None,
                user_message="عايز فينير",
                clinic=self.seed["clinic"],
                patient_phone=PATIENT_PHONE,
            )
        timings = getattr(ctx.exception, "runner_timings", None)
        self.assertIsNotNone(timings)
        # The successful first round is recorded, with its tool dispatch.
        self.assertEqual(len(timings["model_calls"]), 1)
        self.assertEqual(timings["model_calls"][0]["kind"], "tool_loop")
        self.assertEqual(timings["tools"][0]["name"], "search_services")


def _turn_input(**overrides):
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


class TestEmptyReplyHandsOver(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_empty_reply_after_reask_hands_over_without_canned_line(self):
        class SilentClient:
            async def complete(self, messages, tools=None, *, timeout=45.0):
                return ModelResponse(content=None, tool_calls=[])

        runner = SimpleRunner(client=SilentClient())
        outcome = await run_clinic_turn(self.session, _turn_input(), runner=runner)
        self.assertEqual(outcome.blocked_reason, "empty_reply")
        # No reply at all — never a canned line in place of the model.
        self.assertIsNone(outcome.reply)
        # ...and the thread goes to a human instead of staying silent.
        self.assertEqual(outcome.handover_reason, "policy")
        self.assertEqual(outcome.handover_note, "empty_reply")
        self.assertIsNotNone(outcome.handover_packet)

    async def test_model_id_recorded_in_timings(self):
        class NamedClient:
            model = "anthropic/claude-sonnet-5.5"

            async def complete(self, messages, tools=None, *, timeout=45.0):
                return ModelResponse(content="أهلًا بيك")

        fake = NamedClient()
        runner = SimpleRunner(client=fake)
        outcome = await run_clinic_turn(
            self.session, _turn_input(), runner=runner, model_client=fake
        )
        self.assertEqual(outcome.reply, "أهلًا بيك")
        self.assertEqual(outcome.timings.get("model"), "anthropic/claude-sonnet-5.5")


if __name__ == "__main__":
    unittest.main()
