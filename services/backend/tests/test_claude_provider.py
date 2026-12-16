"""Claude provider tests — Anthropic translation, provider selection,
per-clinic model choice, and no key leakage.

The agent speaks OpenAI shapes to every model client; the direct
Anthropic client translates both ways, so the turn coordinator sees
the same ``ModelResponse`` from either path. These tests pin:

* message/tool translation (system concat, tool_use/tool_result,
  image blocks, same-role merging for Anthropic's strict alternation),
* response parsing (text + tool_use, usage token mapping),
* the Anthropic HTTP client (URL, headers, payload, retries, and
  that a failure never carries key material),
* provider selection (gateway vs direct) and the model fallback chain
  (clinic choice wins, else the platform ``LLM_MODEL`` env var),
* that a stored per-clinic (gateway) key is never sent to
  api.anthropic.com.
"""

import json
import unittest
from unittest.mock import patch

import httpx

from app.core.config import get_settings
from app.modules.ai.agents.clinic.llm import (
    ALLOWED_MODEL_IDS,
    AnthropicModelClient,
    EnvModelClient,
    ModelNotConfigured,
    NullModelClient,
    _anthropic_response_to_model,
    _openai_messages_to_anthropic,
    _openai_tools_to_anthropic,
    is_anthropic_model,
    model_client_for,
)
from app.modules.ai.agents.clinic.llm_keys import (
    effective_llm_model,
    model_client_for_tenant,
    set_clinic_llm_key,
)
from tests.helpers import make_session, seed_clinic

DUMMY_GATEWAY_KEY = "sk-gateway-DUMMYKEY-11111"
DUMMY_ANTHROPIC_KEY = "sk-ant-DUMMYKEY-22222"


def _anthropic_ok_response():
    return httpx.Response(
        200,
        json={
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5.5",
            "content": [{"type": "text", "text": "أهلًا بيك"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    )


def _anthropic_tool_response():
    return httpx.Response(
        200,
        json={
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5.5",
            "content": [
                {"type": "text", "text": "هشوف السعر"},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "get_service_details",
                    "input": {"service_id": "abc"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 20, "output_tokens": 8},
        },
    )


def _error_response(status, retry_after=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    return httpx.Response(status, json={"error": {"type": "api_error", "message": "boom"}}, headers=headers)


class _ScriptedAsyncClient:
    """httpx.AsyncClient stand-in serving scripted responses, capturing posts."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.posts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        self.posts.append({"url": str(url), "headers": dict(headers or {}), "json": json})
        return self._responses.pop(0)


class TestAnthropicTranslation(unittest.TestCase):
    def test_messages_system_concat_tool_use_tool_result(self):
        messages = [
            {"role": "system", "content": "base rules"},
            {"role": "system", "content": "context lines"},
            {"role": "user", "content": "بكام الفينير؟"},
            {
                "role": "assistant",
                "content": "هشوف",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search_services", "arguments": '{"query": "فينير"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": '{"services": []}'},
            {"role": "user", "content": "تمام"},
        ]
        system, anthropic = _openai_messages_to_anthropic(messages)
        self.assertEqual(system, "base rules\n\ncontext lines")
        roles = [m["role"] for m in anthropic]
        self.assertEqual(roles, ["user", "assistant", "user"])
        # The two user runs (tool result, then the next user turn) merge.
        self.assertEqual(len(anthropic), 3)
        self.assertEqual(anthropic[0]["content"][0], {"type": "text", "text": "بكام الفينير؟"})
        assistant_blocks = anthropic[1]["content"]
        self.assertEqual(assistant_blocks[0], {"type": "text", "text": "هشوف"})
        self.assertEqual(
            assistant_blocks[1],
            {"type": "tool_use", "id": "call_1", "name": "search_services",
             "input": {"query": "فينير"}},
        )
        user_blocks = anthropic[2]["content"]
        self.assertEqual(user_blocks[0]["type"], "tool_result")
        self.assertEqual(user_blocks[0]["tool_use_id"], "call_1")
        self.assertEqual(user_blocks[1], {"type": "text", "text": "تمام"})

    def test_messages_image_parts_become_image_blocks(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "بعت لي صورة."},
                    {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}},
                ],
            }
        ]
        system, anthropic = _openai_messages_to_anthropic(messages)
        self.assertIsNone(system)
        self.assertEqual(
            anthropic[0]["content"][1],
            {"type": "image", "source": {"type": "url", "url": "https://example.invalid/x.png"}},
        )

    def test_runner_tool_call_arguments_string_is_parsed(self):
        # The translation tolerates an arguments "{}" string (the runner
        # itself now re-sends the real arguments — this pins the parser,
        # not the runner).
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c", "type": "function",
                     "function": {"name": "handover_to_human", "arguments": "{}"}}
                ],
            }
        ]
        _, anthropic = _openai_messages_to_anthropic(messages)
        block = anthropic[0]["content"][0]
        self.assertEqual(block["type"], "tool_use")
        self.assertEqual(block["input"], {})

    def test_tools_openai_to_anthropic(self):
        tools = [
            {"type": "function", "function": {
                "name": "search_services",
                "description": "ابحث",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            }}
        ]
        out = _openai_tools_to_anthropic(tools)
        self.assertEqual(out, [{
            "name": "search_services", "description": "ابحث",
            "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
        }])

    def test_response_parsing_text_and_tool_use(self):
        data = {
            "content": [
                {"type": "text", "text": "هشوف السعر"},
                {"type": "tool_use", "id": "toolu_1",
                 "name": "get_service_details", "input": {"service_id": "abc"}},
            ],
            "usage": {"input_tokens": 20, "output_tokens": 8},
        }
        result = _anthropic_response_to_model(data)
        self.assertEqual(result.content, "هشوف السعر")
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].name, "get_service_details")
        self.assertEqual(result.tool_calls[0].arguments, {"service_id": "abc"})
        self.assertEqual(result.usage, {"prompt_tokens": 20, "completion_tokens": 8})

    def test_response_parsing_text_only(self):
        result = _anthropic_response_to_model({
            "content": [{"type": "text", "text": "أهلًا"}],
            "usage": {"input_tokens": 3, "output_tokens": 2},
        })
        self.assertEqual(result.content, "أهلًا")
        self.assertEqual(result.tool_calls, [])


class TestAnthropicClient(unittest.IsolatedAsyncioTestCase):
    def _client(self, responses):
        stub = _ScriptedAsyncClient(responses)

        def factory(*args, **kwargs):
            return stub

        return factory, stub

    async def _complete(self, responses, **kwargs):
        factory, stub = self._client(responses)
        with patch(
            "app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory
        ):
            client = AnthropicModelClient(
                api_key=DUMMY_ANTHROPIC_KEY,
                base_url="https://api.anthropic.com",
                model="anthropic/claude-sonnet-5.5",
                **kwargs,
            )
            result = await client.complete(
                [
                    {"role": "system", "content": "rules"},
                    {"role": "user", "content": "بكام الفينير؟"},
                ],
                tools=[{"type": "function", "function": {
                    "name": "search_services", "description": "d",
                    "parameters": {"type": "object", "properties": {}},
                }}],
            )
        return result, stub

    async def test_posts_messages_api_shape(self):
        result, stub = await self._complete([_anthropic_tool_response()])
        self.assertEqual(len(stub.posts), 1)
        post = stub.posts[0]
        self.assertTrue(post["url"].endswith("/v1/messages"))
        self.assertEqual(post["headers"]["x-api-key"], DUMMY_ANTHROPIC_KEY)
        self.assertEqual(post["headers"]["anthropic-version"], "2023-06-01")
        payload = post["json"]
        self.assertEqual(payload["model"], "anthropic/claude-sonnet-5.5")
        self.assertEqual(payload["max_tokens"], 2048)
        # Prompt caching (P2-3): the system prompt is sent as a
        # cached text block, not a bare string.
        self.assertEqual(
            payload["system"],
            [{"type": "text", "text": "rules",
              "cache_control": {"type": "ephemeral"}}],
        )
        self.assertEqual(payload["messages"], [{"role": "user", "content": [{"type": "text", "text": "بكام الفينير؟"}]}])
        self.assertEqual(payload["tools"][0]["name"], "search_services")
        self.assertIn("input_schema", payload["tools"][0])
        self.assertEqual(payload["tool_choice"], {"type": "auto"})
        self.assertEqual(result.tool_calls[0].name, "get_service_details")
        self.assertEqual(result.usage, {"prompt_tokens": 20, "completion_tokens": 8})

    async def test_text_response_content(self):
        result, _ = await self._complete([_anthropic_ok_response()])
        self.assertEqual(result.content, "أهلًا بيك")
        self.assertEqual(result.tool_calls, [])

    async def test_transient_429_retried_then_succeeds(self):
        result, stub = await self._complete(
            [_error_response(429), _anthropic_ok_response()]
        )
        self.assertEqual(result.content, "أهلًا بيك")
        self.assertEqual(len(stub.posts), 2)

    async def test_400_fails_immediately_without_key_material(self):
        factory, stub = self._client([_error_response(400)])
        with patch(
            "app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory
        ):
            client = AnthropicModelClient(
                api_key=DUMMY_ANTHROPIC_KEY, model="anthropic/claude-sonnet-5.5"
            )
            with self.assertRaises(Exception) as ctx:
                await client.complete([{"role": "user", "content": "hi"}])
        self.assertNotIn("DUMMYKEY", str(ctx.exception))
        self.assertEqual(len(stub.posts), 1)

    async def test_not_configured_raises_loudly(self):
        client = AnthropicModelClient(api_key="", model="")
        with self.assertRaises(ModelNotConfigured):
            await client.complete([{"role": "user", "content": "hi"}])


class TestEnvClientMaxTokens(unittest.IsolatedAsyncioTestCase):
    """The gateway (OpenAI-compatible) path must cap max_tokens too:
    without it a runaway generation is unbounded latency tail."""

    async def test_payload_carries_max_tokens(self):
        stub = _ScriptedAsyncClient([httpx.Response(200, json={
            "choices": [{"message": {"content": "هلا فيك"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        })])
        with patch(
            "app.modules.ai.agents.clinic.llm.httpx.AsyncClient",
            lambda *a, **k: stub,
        ):
            client = EnvModelClient(
                base_url="https://gateway.example/v1",
                api_key=DUMMY_GATEWAY_KEY,
                model="anthropic/claude-haiku-5.5",
            )
            result = await client.complete(
                [{"role": "user", "content": "بكام التنظيف؟"}]
            )
        self.assertEqual(result.content, "هلا فيك")
        self.assertEqual(stub.posts[0]["json"]["max_tokens"], 2048)


class TestProviderSelection(unittest.TestCase):
    def test_is_anthropic_model(self):
        self.assertTrue(is_anthropic_model("anthropic/claude-sonnet-5.5"))
        self.assertTrue(is_anthropic_model("claude-sonnet-5.5"))
        self.assertTrue(is_anthropic_model("anthropic/claude-haiku-5.5"))
        self.assertFalse(is_anthropic_model("alibaba/qwen3.8-omni-flash"))
        self.assertFalse(is_anthropic_model(""))
        self.assertFalse(is_anthropic_model(None))

    def test_model_options_only_verified_ids(self):
        self.assertIn("anthropic/claude-sonnet-5.5", ALLOWED_MODEL_IDS)
        self.assertIn("alibaba/qwen3.8-omni-flash", ALLOWED_MODEL_IDS)

    def test_qwen_uses_gateway_client(self):
        with (
            patch.object(get_settings(), "anthropic_api_key", ""),
            patch.object(get_settings(), "llm_base_url", "https://ai-gateway.vercel.sh/v1"),
        ):
            client = model_client_for(
                "alibaba/qwen3.8-omni-flash", gateway_api_key=DUMMY_GATEWAY_KEY
            )
        self.assertIsInstance(client, EnvModelClient)
        self.assertEqual(client.model, "alibaba/qwen3.8-omni-flash")

    def test_claude_without_direct_key_uses_gateway_client(self):
        with (
            patch.object(get_settings(), "anthropic_api_key", ""),
            patch.object(get_settings(), "llm_base_url", "https://ai-gateway.vercel.sh/v1"),
        ):
            client = model_client_for(
                "anthropic/claude-sonnet-5.5", gateway_api_key=DUMMY_GATEWAY_KEY
            )
        self.assertIsInstance(client, EnvModelClient)
        self.assertEqual(client.model, "anthropic/claude-sonnet-5.5")
        self.assertEqual(client.api_key, DUMMY_GATEWAY_KEY)

    def test_claude_with_direct_key_uses_anthropic_client(self):
        with patch.object(get_settings(), "anthropic_api_key", DUMMY_ANTHROPIC_KEY):
            client = model_client_for(
                "anthropic/claude-sonnet-5.5", gateway_api_key=DUMMY_GATEWAY_KEY
            )
        self.assertIsInstance(client, AnthropicModelClient)
        self.assertEqual(client.api_key, DUMMY_ANTHROPIC_KEY)
        self.assertEqual(client.model, "anthropic/claude-sonnet-5.5")

    def test_nothing_configured_is_null_client(self):
        with (
            patch.object(get_settings(), "anthropic_api_key", ""),
            patch.object(get_settings(), "llm_base_url", ""),
            patch.object(get_settings(), "llm_api_key", ""),
            patch.object(get_settings(), "llm_model", ""),
        ):
            client = model_client_for(None, gateway_api_key=None)
        self.assertIsInstance(client, NullModelClient)


class TestPerClinicModel(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_chain_clinic_wins_then_platform(self):
        session = await make_session()
        ids = await seed_clinic(session)
        tenant = ids["clinic"].tenant_id
        with patch.object(get_settings(), "llm_model", "alibaba/qwen3.8-omni-flash"):
            model, source = await effective_llm_model(session, tenant)
            self.assertEqual((model, source), ("alibaba/qwen3.8-omni-flash", "platform"))
            ids["clinic"].llm_model = "anthropic/claude-sonnet-5.5"
            await session.commit()
            model, source = await effective_llm_model(session, tenant)
            self.assertEqual((model, source), ("anthropic/claude-sonnet-5.5", "clinic"))
            ids["clinic"].llm_model = None
            await session.commit()
            model, source = await effective_llm_model(session, tenant)
            self.assertEqual((model, source), ("alibaba/qwen3.8-omni-flash", "platform"))

    async def test_stored_gateway_key_with_claude_model_stays_on_gateway(self):
        session = await make_session()
        ids = await seed_clinic(session)
        tenant = ids["clinic"].tenant_id
        ids["clinic"].llm_model = "anthropic/claude-sonnet-5.5"
        await set_clinic_llm_key(session, tenant, ids["clinic"].id, DUMMY_GATEWAY_KEY)
        await session.commit()
        with (
            patch.object(get_settings(), "anthropic_api_key", ""),
            patch.object(get_settings(), "llm_base_url", "https://ai-gateway.vercel.sh/v1"),
            patch.object(get_settings(), "llm_model", "alibaba/qwen3.8-omni-flash"),
        ):
            client = await model_client_for_tenant(session, tenant)
        # The stored key is a gateway key: it must go to the gateway
        # client (which serves Claude), never to api.anthropic.com.
        self.assertIsInstance(client, EnvModelClient)
        self.assertEqual(client.api_key, DUMMY_GATEWAY_KEY)
        self.assertEqual(client.model, "anthropic/claude-sonnet-5.5")

    async def test_clinic_model_without_stored_key_still_applies(self):
        # Regression (2026-12-05): the fallback used to return
        # default_model_client() — the platform default — so a clinic
        # that picked Claude in the dashboard still ran on Qwen unless
        # it also stored its own gateway key. The clinic's choice
        # applies with the platform gateway key.
        session = await make_session()
        ids = await seed_clinic(session)
        tenant = ids["clinic"].tenant_id
        ids["clinic"].llm_model = "anthropic/claude-sonnet-5.5"
        await session.commit()
        with (
            patch.object(get_settings(), "anthropic_api_key", ""),
            patch.object(get_settings(), "llm_base_url", "https://ai-gateway.vercel.sh/v1"),
            patch.object(get_settings(), "llm_api_key", DUMMY_GATEWAY_KEY),
            patch.object(get_settings(), "llm_model", "alibaba/qwen3.8-omni-flash"),
        ):
            client = await model_client_for_tenant(session, tenant)
        self.assertIsInstance(client, EnvModelClient)
        self.assertEqual(client.api_key, DUMMY_GATEWAY_KEY)
        self.assertEqual(client.model, "anthropic/claude-sonnet-5.5")

    async def test_direct_anthropic_wins_when_key_configured(self):
        session = await make_session()
        ids = await seed_clinic(session)
        tenant = ids["clinic"].tenant_id
        ids["clinic"].llm_model = "anthropic/claude-sonnet-5.5"
        await session.commit()
        with patch.object(get_settings(), "anthropic_api_key", DUMMY_ANTHROPIC_KEY):
            client = await model_client_for_tenant(session, tenant)
        self.assertIsInstance(client, AnthropicModelClient)
        self.assertEqual(client.api_key, DUMMY_ANTHROPIC_KEY)

    async def test_no_key_no_model_is_null_client(self):
        session = await make_session()
        ids = await seed_clinic(session)
        tenant = ids["clinic"].tenant_id
        with (
            patch.object(get_settings(), "anthropic_api_key", ""),
            patch.object(get_settings(), "llm_base_url", ""),
            patch.object(get_settings(), "llm_api_key", ""),
            patch.object(get_settings(), "llm_model", ""),
        ):
            client = await model_client_for_tenant(session, tenant)
        self.assertIsInstance(client, NullModelClient)
