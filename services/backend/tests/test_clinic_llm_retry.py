"""LLM client resilience tests — retries on transient gateway failures.

One 429/502/503/504 used to kill the whole turn. These tests pin the
retry behavior in `llm.py`: transient statuses are retried (up to 4
attempts), Retry-After is honored (capped at 20s), and non-retryable
statuses fail immediately.
"""

import json
import unittest
from unittest.mock import patch

import httpx

from app.core.errors import DomainError
from app.modules.ai.agents.clinic.llm import EnvModelClient


def _ok_response():
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "أهلًا بيك", "tool_calls": None}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
    )


def _error_response(status, retry_after=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    return httpx.Response(status, json={"error": "boom"}, headers=headers)


class _ScriptedAsyncClient:
    """httpx.AsyncClient stand-in serving scripted responses."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.posts = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        self.posts += 1
        return self._responses.pop(0)


class TestLlmRetry(unittest.IsolatedAsyncioTestCase):
    def _client(self, responses):
        stub = _ScriptedAsyncClient(responses)

        def factory(*args, **kwargs):
            # One stub for all attempts: retries must consume the SAME
            # script, or every attempt would see the first response again.
            return stub

        return factory, stub

    async def _complete(self, responses):
        factory, stub = self._client(responses)
        with patch(
            "app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory
        ):
            client = EnvModelClient(
                base_url="https://example.invalid/v1",
                api_key="test",
                model="test-model",
            )
            result = await client.complete([{"role": "user", "content": "hi"}])
        return result, stub

    async def test_transient_503_retried_then_succeeds(self):
        result, stub = await self._complete(
            [_error_response(503), _error_response(502), _ok_response()]
        )
        self.assertEqual(result.content, "أهلًا بيك")
        self.assertEqual(stub.posts, 3)

    async def test_429_retried_then_succeeds(self):
        result, stub = await self._complete([_error_response(429, retry_after=0), _ok_response()])
        self.assertEqual(result.content, "أهلًا بيك")
        self.assertEqual(stub.posts, 2)

    async def test_persistent_503_fails_after_four_attempts(self):
        factory, stub = self._client(
            [
                _error_response(503),
                _error_response(503),
                _error_response(503),
                _error_response(503),
            ]
        )
        with patch(
            "app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory
        ):
            client = EnvModelClient(
                base_url="https://example.invalid/v1",
                api_key="test",
                model="test-model",
            )
            with self.assertRaises(DomainError):
                await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(stub.posts, 4)

    async def test_backoff_waits_are_1s_then_2s(self):
        # Live 429s did not clear in 0.5s/1s: retries now wait 1s, 2s, 4s.
        from unittest.mock import AsyncMock

        waits = []
        factory, stub = self._client(
            [_error_response(503), _error_response(503), _ok_response()]
        )
        with (
            patch("app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory),
            patch(
                "app.modules.ai.agents.clinic.llm.asyncio.sleep",
                new=AsyncMock(side_effect=lambda s: waits.append(s)),
            ),
        ):
            client = EnvModelClient(
                base_url="https://example.invalid/v1",
                api_key="test",
                model="test-model",
            )
            result = await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(result.content, "أهلًا بيك")
        self.assertEqual(waits, [1.0, 2.0])

    async def test_retry_after_capped_at_20_seconds(self):
        from unittest.mock import AsyncMock

        waits = []
        factory, stub = self._client(
            [_error_response(429, retry_after=120), _ok_response()]
        )
        with (
            patch("app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory),
            patch(
                "app.modules.ai.agents.clinic.llm.asyncio.sleep",
                new=AsyncMock(side_effect=lambda s: waits.append(s)),
            ),
        ):
            client = EnvModelClient(
                base_url="https://example.invalid/v1",
                api_key="test",
                model="test-model",
            )
            result = await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(result.content, "أهلًا بيك")
        self.assertEqual(waits, [20.0])

    async def test_400_fails_immediately_without_retry(self):
        factory, stub = self._client([_error_response(400)])
        with patch(
            "app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory
        ):
            client = EnvModelClient(
                base_url="https://example.invalid/v1",
                api_key="test",
                model="test-model",
            )
            with self.assertRaises(DomainError):
                await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(stub.posts, 1)

    async def test_401_fails_immediately_without_retry(self):
        factory, stub = self._client([_error_response(401)])
        with patch(
            "app.modules.ai.agents.clinic.llm.httpx.AsyncClient", factory
        ):
            client = EnvModelClient(
                base_url="https://example.invalid/v1",
                api_key="test",
                model="test-model",
            )
            with self.assertRaises(DomainError):
                await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(stub.posts, 1)


if __name__ == "__main__":
    unittest.main()
