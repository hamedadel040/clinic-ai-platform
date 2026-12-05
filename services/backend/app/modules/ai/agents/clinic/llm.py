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

import json
import logging
from dataclasses import dataclass, field

import httpx

from app.core.config import get_settings
from app.core.errors import DomainError

logger = logging.getLogger(__name__)


class ModelNotConfigured(DomainError):
    """No model client is configured (LLM_BASE_URL / LLM_API_KEY / LLM_MODEL)."""

    code = "model_not_configured"
    default_message = "no LLM model client configured"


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
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            logger.warning("clinic.llm_http_error status=%s", exc.response.status_code)
            raise DomainError(f"model call failed: HTTP {exc.response.status_code}") from exc
        except Exception as exc:
            raise DomainError(f"model call failed: {exc}") from exc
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
    """Env client when configured, else the loud null client."""
    client = EnvModelClient()
    return client if client.configured else NullModelClient()
