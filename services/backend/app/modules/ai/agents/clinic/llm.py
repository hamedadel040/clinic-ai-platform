"""Model client interface — env-configured, OpenAI-compatible.

The clinic agent never imports a provider SDK directly. It talks to a
``ModelClient``: ``complete(messages, tools) -> ModelResponse``. Two
implementations ship:

* ``EnvModelClient`` — POSTs to ``LLM_BASE_URL``/chat/completions with
  ``LLM_API_KEY`` and ``LLM_MODEL`` (any OpenAI-compatible endpoint:
  OpenAI, a local gateway, the platform's gateway). No key is bundled.
* ``NullModelClient`` — raises ``ModelNotConfigured`` on every call;
  used when the endpoint is not configured, so a turn fails loudly
  instead of pretending to answer.

The runner and the image classifier both take a client, so tests
substitute a fake without touching this module.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

import httpx

from app.core.config import get_settings
from app.core.errors import DomainError

logger = logging.getLogger(__name__)

#: HTTP statuses worth one more try (rate limit / gateway / upstream).
#: 4xx other than 429 is a request the gateway will reject again — no retry.
_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
#: Attempts per model call (first try + retries) and backoff between them.
#: A per-minute gateway rate limit (429) does not clear in half a second:
#: live testing showed 3 attempts with 0.5s/1s backoff all 429ing in a
#: row, so retries now wait longer (1s, 2s, 4s) and honor a Retry-After
#: header up to 20s. Total worst-case wait is ~27s, inside a 45s turn.
_MAX_ATTEMPTS = 4
_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0)
#: A Retry-After header is honored, but never longer than this.
_MAX_RETRY_AFTER_SECONDS = 20.0


class ModelNotConfigured(DomainError):
    """No model client is configured (LLM_BASE_URL / LLM_API_KEY / LLM_MODEL)."""

    code = "model_not_configured"
    default_message = "no LLM model client configured"


class _RetryableModelError(Exception):
    """A transient model-call failure: worth one more try.

    Carries the HTTP status (None for a transport failure) and the
    server's Retry-After in seconds, if it sent one.
    """

    def __init__(self, message: str, *, status_code: int | None, retry_after: float | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _retry_after_seconds(response) -> float | None:
    """The server's Retry-After header, capped — None when absent/invalid."""
    raw = response.headers.get("retry-after") if hasattr(response, "headers") else None
    if raw is None:
        return None
    try:
        return max(0.0, min(float(raw), _MAX_RETRY_AFTER_SECONDS))
    except (TypeError, ValueError):
        return None


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict = field(default_factory=dict)


@dataclass
class ModelResponse:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class ModelClient:
    """Protocol: one chat completion (tools optional)."""

    async def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        *,
        timeout: float = 45.0,
    ) -> ModelResponse:
        raise NotImplementedError


class NullModelClient(ModelClient):
    """Fails loudly — a turn without a model must not pretend to answer."""

    async def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        *,
        timeout: float = 45.0,
    ) -> ModelResponse:
        raise ModelNotConfigured(
            "set LLM_BASE_URL, LLM_API_KEY and LLM_MODEL to enable the clinic agent"
        )


class EnvModelClient(ModelClient):
    """OpenAI-compatible chat-completions client from environment settings."""

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None):
        settings = get_settings()
        self.base_url = (base_url if base_url is not None else settings.llm_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.llm_api_key
        self.model = model if model is not None else settings.llm_model

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def _require_configured(self) -> None:
        if not self.configured:
            raise ModelNotConfigured(
                "set LLM_BASE_URL, LLM_API_KEY and LLM_MODEL to enable the clinic agent"
            )

    async def _post_once(self, payload: dict, *, timeout: float) -> dict:
        """One POST to the chat-completions endpoint.

        Raises `_RetryableModelError` for transient failures (retryable
        HTTP status, timeout, dropped connection) and `DomainError` for
        anything that retrying won't fix.
        """
        try:
            # trust_env=False: httpx's default proxy-from-env parsing crashes
            # on this VM's no_proxy (bracketed IPv6 entries like [::1] become
            # the unparseable pattern "all://*[::1]"), and the model endpoint
            # is explicitly configured via LLM_BASE_URL — it must never be
            # silently routed through an ambient egress proxy anyway.
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise _RetryableModelError(
                f"model transport failed: {exc}",
                status_code=None,
            ) from exc
        except Exception as exc:
            raise DomainError(f"model call failed: {exc}") from exc
        if response.status_code in _RETRYABLE_STATUS:
            raise _RetryableModelError(
                f"model call failed: HTTP {response.status_code}",
                status_code=response.status_code,
                retry_after=_retry_after_seconds(response),
            )
        if response.status_code >= 400:
            logger.warning("clinic.llm_http_error status=%s", response.status_code)
            raise DomainError(f"model call failed: HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise DomainError("model returned invalid JSON") from exc

    async def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        *,
        timeout: float = 45.0,
    ) -> ModelResponse:
        self._require_configured()
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        # One transient gateway blip (429 / 502 / 503 / 504, timeout,
        # dropped connection) must not kill the turn: retry with
        # exponential backoff, honoring Retry-After. A non-retryable
        # status (400 / 401 / 403 / 404 / 422) fails immediately — the
        # gateway will reject the same request again.

        data: dict | None = None
        last_error: Exception | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                data = await self._post_once(payload, timeout=timeout)
                last_error = None
                break
            except _RetryableModelError as exc:
                last_error = exc
                logger.warning(
                    "clinic.llm_retry attempt=%s/%s status=%s",
                    attempt,
                    _MAX_ATTEMPTS,
                    exc.status_code,
                )
                if attempt >= _MAX_ATTEMPTS:
                    break
                # The server's Retry-After wins; otherwise exponential
                # backoff for this attempt (1s, 2s, then 4s).
                wait = exc.retry_after
                if wait is None:
                    wait = _RETRY_BACKOFF_SECONDS[attempt - 1]
                await asyncio.sleep(wait)
        if data is None:
            raise DomainError(f"model call failed: {last_error}") from last_error
        try:
            choice = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise DomainError("model returned no choices") from exc
        tool_calls: list[ToolCall] = []
        for raw in choice.get("tool_calls") or []:
            fn = raw.get("function") or {}
            try:
                arguments = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            tool_calls.append(
                ToolCall(id=raw.get("id") or "", name=fn.get("name") or "", arguments=arguments)
            )
        return ModelResponse(
            content=choice.get("content"),
            tool_calls=tool_calls,
            usage=data.get("usage") or {},
        )


def default_model_client() -> ModelClient:
    """Env client when configured, else the loud null client.

    This is the PLATFORM fallback. A clinic turn should resolve its
    client through ``llm_keys.model_client_for_tenant`` instead, which
    prefers the clinic's own stored key (``PUT /api/settings/llm-key``)
    and falls back to this.
    """
    client = EnvModelClient()
    return client if client.configured else NullModelClient()
