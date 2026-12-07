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
                        ToolCall(id="1", name="lookup_service", arguments={"query": "فينير"})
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
        self.assertEqual(call["function"]["name"], "lookup_service")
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
                            ToolCall(id="1", name="lookup_service", arguments={"query": "فينير"})
                        ]
                    )
                raise DomainError("model call failed: HTTP 429")

        runner = SimpleRunner(client=FlakyClient())
        with self.assertRaises(DomainError):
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
        # The runner keeps the failed call on itself (probe c568d39c):
        # the successful first round AND the failed second call, the
        # latter marked failed with its seconds.
        calls = runner.last_model_calls
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["kind"], "tool_loop")
        self.assertNotIn("failed", calls[0])
        self.assertTrue(calls[1]["failed"])
        self.assertGreaterEqual(calls[1]["seconds"], 0.0)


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

    async def test_empty_reply_after_reask_hands_over_with_fixed_ack(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        class SilentClient:
            async def complete(self, messages, tools=None, *, timeout=45.0):
                return ModelResponse(content=None, tool_calls=[])

        runner = SimpleRunner(client=SilentClient())
        outcome = await run_clinic_turn(self.session, _turn_input(), runner=runner)
        self.assertEqual(outcome.blocked_reason, "empty_reply")
        # Decision 8.4: the patient gets the fixed technical ack —
        # never silence, never a model-written line.
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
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


class TestParallelToolDispatch(unittest.IsolatedAsyncioTestCase):
    """One round, several read-only tool calls: they run concurrently,
    each on its own fresh session, and the transcript keeps the model's
    original call order. Writes (get_free_slots records the pending
    booking on the turn's session) stay sequential."""

    async def asyncSetUp(self):
        # Own engine + maker (StaticPool :memory: shares one
        # connection), so the parallel batch's fresh sessions see the
        # same seeded data as the turn's session.
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool

        from app.core.db import Base

        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.maker = async_sessionmaker(self.engine, expire_on_commit=False)
        self.session = self.maker()
        self.seed = await seed_clinic(self.session)
        self.factory_calls = {"n": 0}

    def _factory(self):
        self.factory_calls["n"] += 1
        return self.maker()

    async def asyncTearDown(self):
        await self.session.close()
        await self.engine.dispose()

    async def test_two_reads_run_in_parallel_on_fresh_sessions(self):
        veneer_id = str(self.seed["veneer"].id)

        class TwoReadsClient:
            def __init__(self):
                self.calls = 0

            async def complete(self, messages, tools=None, *, timeout=45.0):
                self.calls += 1
                if self.calls == 1:
                    return ModelResponse(
                        tool_calls=[
                            ToolCall(
                                id="1",
                                name="lookup_service",
                                arguments={"service_id": veneer_id},
                            ),
                            ToolCall(
                                id="2",
                                name="get_clinic_info",
                                arguments={"topic": "hours"},
                            ),
                        ]
                    )
                return ModelResponse(content="الفينير بـ 1500 ريال")

        runner = SimpleRunner(
            client=TwoReadsClient(), session_factory=self._factory
        )
        outcome = await run_clinic_turn(
            self.session, _turn_input(body="بكام الفينير؟"), runner=runner
        )
        self.assertEqual(outcome.reply, "الفينير بـ 1500 ريال")
        # One fresh session per parallel call.
        self.assertEqual(self.factory_calls["n"], 2)
        tool_timings = outcome.timings["runner"]["tools"]
        parallel = [t for t in tool_timings if t.get("parallel")]
        self.assertEqual(len(parallel), 2)
        self.assertEqual(
            {t["name"] for t in parallel},
            {"lookup_service", "get_clinic_info"},
        )
        # Transcript order is the model's call order, not finish order.
        self.assertEqual(
            [c["name"] for c in outcome.tool_calls_made],
            ["lookup_service", "lookup_service", "get_clinic_info"],
        )

    async def test_free_slots_stays_sequential_on_turn_session(self):
        # get_free_slots records the pending booking on the turn's
        # session — a fresh session would lose the write on close, so
        # it must never join the parallel batch.
        class SlotsClient:
            def __init__(self):
                self.calls = 0

            async def complete(self, messages, tools=None, *, timeout=45.0):
                self.calls += 1
                if self.calls == 1:
                    return ModelResponse(
                        tool_calls=[
                            ToolCall(
                                id="1",
                                name="get_free_slots",
                                arguments={"date": "tomorrow"},
                            )
                        ]
                    )
                return ModelResponse(content="بكرة فيه مواعيد فاضية")

        runner = SimpleRunner(client=SlotsClient(), session_factory=self._factory)
        outcome = await run_clinic_turn(
            self.session,
            _turn_input(body="عايز أحجز فينير بكرة"),
            runner=runner,
        )
        self.assertEqual(self.factory_calls["n"], 0)
        self.assertNotIn(
            True, [t.get("parallel") for t in outcome.timings["runner"]["tools"]]
        )
        self.assertEqual(outcome.reply, "بكرة فيه مواعيد فاضية")


class TestVerifierDoctorNameExclusion(unittest.IsolatedAsyncioTestCase):
    """Report finding (a): a patient named سارة + a doctor named
    د. سارة أحمد used to block every reply that mentioned the doctor."""

    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        from app.modules.ai.agents.clinic.models import Patient

        self.session.add_all(
            [
                Patient(tenant_id=TENANT_ID, phone="+966500000099", name="سارة"),
                Patient(tenant_id=TENANT_ID, phone="+966500000098", name="خالد أحمد"),
            ]
        )
        await self.session.commit()

    async def asyncTearDown(self):
        await self.session.close()

    async def test_reply_mentioning_doctor_passes(self):
        from app.modules.ai.agents.clinic.verify import verify_reply

        reason = await verify_reply(
            self.session,
            tenant_id=TENANT_ID,
            clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply="تمام، معادك مع د. سارة أحمد بكرة الساعة 10",
        )
        self.assertIsNone(reason)

    async def test_genuinely_other_patient_name_still_blocked(self):
        from app.modules.ai.agents.clinic.verify import verify_reply

        reason = await verify_reply(
            self.session,
            tenant_id=TENANT_ID,
            clinic_id=self.seed["clinic"].id,
            patient_phone=PATIENT_PHONE,
            reply="خالد أحمد حجز نفس المعاد",
        )
        self.assertEqual(reason, "pii:other_patient_name")


class TestPromptTrimAndRegenLanguage(unittest.TestCase):
    """Prompt size (~5k tokens/call, resent every round): pydantic
    titles are pure bloat. And the grounding-regen instruction was
    English, which flipped a regen reply to English."""

    def test_tool_schemas_carry_no_title_keys(self):
        import json

        from app.modules.ai.agents.clinic.tools import specs as tool_specs

        schemas = tool_specs.tool_schemas()
        self.assertEqual(len(schemas), 8)
        self.assertNotIn('"title"', json.dumps(schemas, ensure_ascii=False))
        # Schemas still describe their arguments.
        search = next(s for s in schemas if s["function"]["name"] == "lookup_service")
        self.assertIn("query", search["function"]["parameters"]["properties"])

    def test_regen_instruction_is_arabic_and_keeps_patient_language(self):
        from app.modules.ai.agents.clinic.grounding import CORRECTION_INSTRUCTION

        self.assertIn("بنفس لغة المريض", CORRECTION_INSTRUCTION)
        self.assertFalse(
            any(ch.isascii() and ch.isalpha() for ch in CORRECTION_INSTRUCTION),
            "regen instruction must not be in English",
        )


if __name__ == "__main__":
    unittest.main()
