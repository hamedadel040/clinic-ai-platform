"""Runner tool-call dedupe tests — identical calls in one turn run once.

Live observation (2026-12-05): turn 1 called search_services twice for
the same query, burning an extra model round and extra gateway tokens
on a rate-limited key. The runner now serves the cached outcome for a
repeat (name, arguments) pair instead of re-dispatching — a repeat
booking-shaped call can therefore never double-apply a side effect.
"""

import unittest
from unittest.mock import patch

from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.runner import SimpleRunner
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


class _FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)

    async def complete(self, messages, tools=None, *, timeout=45.0):
        return self._responses.pop(0)


class TestToolCallDedupe(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_repeated_identical_tool_call_dispatched_once(self):
        from app.modules.ai.agents.clinic.tools import specs as tool_specs

        calls = []
        orig_dispatch = tool_specs.dispatch

        async def counting(ctx, name, args):
            calls.append((name, dict(args)))
            return await orig_dispatch(ctx, name, args)

        client = _FakeClient(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="1",
                            name="search_services",
                            arguments={"query": "فينير"},
                        )
                    ]
                ),
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="2",
                            name="search_services",
                            arguments={"query": "فينير"},
                        )
                    ]
                ),
                ModelResponse(content="الفينير متاح عندنا"),
            ]
        )
        runner = SimpleRunner(client=client)
        with patch.object(tool_specs, "dispatch", counting):
            result = await runner.run(
                self.session,
                TENANT_ID,
                agent_id=AGENT_ID,
                conversation_id=CONVERSATION_ID,
                inbound_message_id=None,
                user_message="عايز فينير",
                clinic=self.seed["clinic"],
                patient_phone=PATIENT_PHONE,
            )
        # All three rounds are recorded (the model sees a result each
        # time), but the tool itself ran once — as the pre-fetch, before
        # round 1; both model calls are served from the prefetch-seeded
        # cache instead of re-dispatching.
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "search_services")
        self.assertEqual(len(result.tool_calls_made), 3)
        self.assertEqual(result.tool_calls_made[0]["status"], "ok")
        self.assertEqual(result.tool_calls_made[1]["status"], "ok")
        self.assertEqual(result.tool_calls_made[2]["status"], "ok")
        self.assertTrue(result.timings["tools"][0]["prefetched"])
        self.assertTrue(result.timings["tools"][1]["cached"])
        self.assertEqual(result.content, "الفينير متاح عندنا")

    async def test_different_arguments_still_dispatch_twice(self):
        from app.modules.ai.agents.clinic.tools import specs as tool_specs

        calls = []
        orig_dispatch = tool_specs.dispatch

        async def counting(ctx, name, args):
            calls.append((name, dict(args)))
            return await orig_dispatch(ctx, name, args)

        client = _FakeClient(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="1",
                            name="search_services",
                            arguments={"query": "فينير"},
                        )
                    ]
                ),
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="2",
                            name="search_services",
                            arguments={"query": "تنظيف"},
                        )
                    ]
                ),
                ModelResponse(content="تمام"),
            ]
        )
        runner = SimpleRunner(client=client)
        with patch.object(tool_specs, "dispatch", counting):
            await runner.run(
                self.session,
                TENANT_ID,
                agent_id=AGENT_ID,
                conversation_id=CONVERSATION_ID,
                inbound_message_id=None,
                user_message="عايز فينير وتنظيف",
                clinic=self.seed["clinic"],
                patient_phone=PATIENT_PHONE,
            )
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
