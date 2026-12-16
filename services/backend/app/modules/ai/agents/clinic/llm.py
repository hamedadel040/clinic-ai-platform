"""Model client interface — env-configured, OpenAI-compatible + Anthropic.

The clinic agent never imports a provider SDK directly. It talks to a
``ModelClient``: ``complete(messages, tools) -> ModelResponse``. Three
implementations ship:

* ``EnvModelClient`` — POSTs to ``LLM_BASE_URL``/chat/completions with
  ``LLM_API_KEY`` and ``LLM_MODEL`` (any OpenAI-compatible endpoint:
  OpenAI, a local gateway, the platform's gateway). No key is bundled.
  The Vercel AI Gateway serves Anthropic models through this same
  endpoint, so a Claude model id works here with the gateway key.
* ``AnthropicModelClient`` — POSTs to the Anthropic Messages API
  (``ANTHROPIC_BASE_URL``/v1/messages, default api.anthropic.com)
  with ``ANTHROPIC_API_KEY``. Used only when a direct Anthropic key is
  configured AND the effective model is a Claude model. It translates
  the runner's OpenAI-shaped messages/tools into Anthropic shapes and
  the response back, so the turn coordinator sees exactly the same
  ``ModelResponse`` (content + tool calls + usage) from either path.
* ``NullModelClient`` — raises ``ModelNotConfigured`` on every call;
  used when the endpoint is not configured, so a turn fails loudly
  instead of pretending to answer.

Provider selection lives in ``model_client_for`` / ``llm_keys.
model_client_for_tenant``: a clinic's own model choice (``PATCH
/api/agent/config`` → ``clinics.llm_model``) wins, else the ``LLM_MODEL``
env var. A Claude model id with a direct Anthropic key goes direct;
everything else goes through the gateway client — including Claude
through the gateway. The per-clinic stored key (``PUT
/api/settings/llm-key``) is always a *gateway* key, so it is never sent
to api.anthropic.com; the direct path uses only ``ANTHROPIC_API_KEY``.

The runner and the image classifier both take a client, so tests
substitute a fake without touching this module.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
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
#: Anthropic API version header (the Messages API pins the version).
_ANTHROPIC_VERSION = "2023-06-01"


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


async def _with_retries(post_once, *, timeout: float) -> tuple[dict, dict]:
    """Run one POST callable with the shared retry policy.

    Returns ``(data, stats)`` where stats records how hard the call
    was: ``attempts`` (1 = no retry), ``retry_wait_s`` (total seconds
    slept between attempts), ``statuses`` (the HTTP status of each
    failed attempt, None for a transport failure) and
    ``attempts_detail`` (one entry per attempt: ``attempt``,
    ``seconds`` — the HTTP round-trip for that attempt alone, not
    counting the retry sleep — and ``status``: the HTTP status, ``ok``
    for the attempt that succeeded, None for a transport failure,
    ``"error"`` for a non-retryable failure). The per-attempt seconds
    are what the latency breakdown uses to show where the time went
    inside one model call (a 429 attempt that took 8s + a 4s retry
    sleep + a 6s success reads very differently from a single 18s
    generation). A non-retryable failure raises immediately; exhaustion
    after ``_MAX_ATTEMPTS`` raises ``DomainError``. No key material
    ever appears in these errors (only the HTTP status).

    ``timeout`` is a DEADLINE for the whole call, not per attempt: the
    runner passes the turn's remaining budget, and a retry sleep is
    capped at what is left of it. Live runs showed a single call
    started with ~5s of budget left sleeping 20s+20s on 429s and
    returning after 48s — the runner's 45s budget only stops STARTING
    new calls, it cannot interrupt a call already retrying. Each
    attempt also gets the remaining time as its socket timeout, so the
    call can never run past the deadline by more than one attempt.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    data: dict | None = None
    last_error: Exception | None = None
    stats: dict = {
        "attempts": 0,
        "retry_wait_s": 0.0,
        "statuses": [],
        "attempts_detail": [],
    }
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        stats["attempts"] = attempt
        _attempt_started = time.monotonic()
        try:
            data = await post_once(timeout=max(0.0, deadline - time.monotonic()))
            stats["attempts_detail"].append({
                "attempt": attempt,
                "seconds": round(time.monotonic() - _attempt_started, 3),
                "status": "ok",
            })
            last_error = None
            break
        except _RetryableModelError as exc:
            stats["attempts_detail"].append({
                "attempt": attempt,
                "seconds": round(time.monotonic() - _attempt_started, 3),
                "status": exc.status_code,
            })
            last_error = exc
            stats["statuses"].append(exc.status_code)
            logger.warning(
                "clinic.llm_retry attempt=%s/%s status=%s",
                attempt,
                _MAX_ATTEMPTS,
                exc.status_code,
            )
            if attempt >= _MAX_ATTEMPTS:
                break
            wait = exc.retry_after
            if wait is None:
                wait = _RETRY_BACKOFF_SECONDS[attempt - 1]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # No budget left for another attempt: fail now instead
                # of sleeping past the turn deadline.
                break
            wait = min(wait, remaining)
            stats["retry_wait_s"] = round(stats["retry_wait_s"] + wait, 3)
            await asyncio.sleep(wait)
        except DomainError as exc:
            # A non-retryable failure (400/401/403/404/422): the one
            # attempt still counts — record it and carry the partial
            # stats on the error, so the caller (runner._complete) can
            # show the attempt instead of a bare failure.
            stats["attempts_detail"].append({
                "attempt": attempt,
                "seconds": round(time.monotonic() - _attempt_started, 3),
                "status": "error",
            })
            exc.details = {**getattr(exc, "details", {}), "call_stats": stats}
            raise
    if data is None:
        # Exhaustion (or no budget left for another attempt): the
        # caller never sees `stats` on the success path, so carry it
        # on the error — without it a 4×429 call that burned 40s
        # would look identical to a call that failed instantly.
        raise DomainError(
            f"model call failed: {last_error}",
            details={"call_stats": stats},
        ) from last_error
    return data, stats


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
    #: Wall-clock seconds this one model call took (all attempts).
    seconds: float = 0.0
    #: Retry detail from ``_with_retries``: attempts / retry_wait_s /
    #: statuses / attempts_detail. Empty for a fake/test client that
    #: never posts.
    call_stats: dict = field(default_factory=dict)
    #: The model's own reasoning/thinking for this call, verbatim, when
    #: the provider returns it separately from the reply (OpenAI-
    #: compatible ``reasoning_content`` from Qwen3-style models, or
    #: Anthropic ``thinking`` blocks). None when the provider does not
    #: return separate reasoning — the transcript's assistant turns
    #: (pre-tool-call text) are the fallback record of what the model
    #: said before acting. Never contains secrets; it is the model's
    #: own words about the turn.
    reasoning: str | None = None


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


class _PooledHttpClient:
    """One keep-alive httpx client per model-client instance.

    Every ``complete()`` used to build a fresh ``httpx.AsyncClient``
    per POST — a new TLS handshake to the gateway on every model round
    (2-4 per turn) and on every retry attempt. A turn's client instance
    lives for one turn, so one pooled client reuses the connection
    across all of the turn's calls. The caller closes it with
    ``aclose()`` when the turn is done (best-effort; a client that is
    never closed just leaks pooled connections until GC).
    """

    _http: httpx.AsyncClient | None = None

    def _http_client(self, *, timeout: float) -> httpx.AsyncClient:
        """The instance's client, (re)created with this call's timeout.

        The timeout is per call (the runner passes the turn's remaining
        budget), so it is refreshed on every use; the underlying
        connection pool survives across calls.
        """
        client = self._http
        if client is None:
            client = httpx.AsyncClient(timeout=timeout, trust_env=False)
            self._http = client
        else:
            try:
                client.timeout = httpx.Timeout(timeout)
            except Exception:  # noqa: BLE001 — a stub client just ignores it
                pass
        return client

    async def aclose(self) -> None:
        """Close the pooled client, if one was ever created."""
        client, self._http = self._http, None
        if client is None:
            return
        close = getattr(client, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception:  # noqa: BLE001 — close is best-effort
            pass


# ---------------------------------------------------------------------------
# Anthropic translation — OpenAI shapes in, Anthropic shapes out, and back.
# Pure functions, so tests cover them without any HTTP.
# ---------------------------------------------------------------------------

#: Model-id prefixes that mean "this model is served by Anthropic"
#: (directly, or through the gateway under its ``anthropic/`` id).
_ANTHROPIC_MODEL_PREFIXES = ("anthropic/", "claude-")


def is_anthropic_model(model: str | None) -> bool:
    """True when a model id is a Claude model (gateway or direct)."""
    mid = (model or "").strip().lower()
    return any(mid.startswith(prefix) for prefix in _ANTHROPIC_MODEL_PREFIXES)


#: Model ids the dashboard may offer per clinic. Every id here was
#: verified present on the Vercel AI Gateway model list (2026-12-05,
#: 531 models); the platform default stays Qwen 3.8 Omni Flash
#: (``LLM_MODEL`` env). Do not add an id here without verifying it
#: exists on the gateway first — a bad id fails every turn loudly.
MODEL_OPTIONS: tuple[dict, ...] = (
    {"id": "alibaba/qwen3.8-omni-flash", "label": "Qwen 3.8 Omni Flash (default)", "provider": "gateway"},
    {"id": "anthropic/claude-sonnet-5.5", "label": "Claude Sonnet 5.5", "provider": "gateway"},
    {"id": "anthropic/claude-haiku-5.5", "label": "Claude Haiku 5.5", "provider": "gateway"},
    {"id": "anthropic/claude-opus-5.5", "label": "Claude Opus 5.5", "provider": "gateway"},
)
#: The only model ids ``PATCH /api/agent/config`` accepts.
ALLOWED_MODEL_IDS = frozenset(option["id"] for option in MODEL_OPTIONS)


def _openai_tools_to_anthropic(tools: list[dict] | None) -> list[dict]:
    """OpenAI function tools -> Anthropic tools (``input_schema``)."""
    out: list[dict] = []
    for tool in tools or []:
        fn = tool.get("function") or {}
        out.append(
            {
                "name": fn.get("name") or "",
                "description": fn.get("description") or "",
                "input_schema": fn.get("parameters")
                or {"type": "object", "properties": {}},
            }
        )
    return out


def _user_content_blocks(content) -> list[dict]:
    """An OpenAI user content (str or parts list) -> Anthropic blocks."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict] = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("text"):
            blocks.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url")
            if url:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
    return blocks


def _append_anthropic(messages: list[dict], role: str, blocks) -> None:
    """Append blocks to the Anthropic message list, merging same-role runs.

    Anthropic requires strict user/assistant alternation; the runner's
    transcript can produce two user messages in a row (a tool result
    followed by the next user turn), so consecutive same-role blocks
    merge into one message instead of failing the call.
    """
    if isinstance(blocks, dict):
        blocks = [blocks]
    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].extend(blocks)
    else:
        messages.append({"role": role, "content": list(blocks)})


def _openai_messages_to_anthropic(messages: list[dict]) -> tuple[str | None, list[dict]]:
    """Split OpenAI messages into (system text, Anthropic messages).

    System messages concatenate (in order) into one ``system`` string.
    Assistant ``tool_calls`` become ``tool_use`` blocks; ``role: "tool"``
    messages become user ``tool_result`` blocks. Unknown roles are
    treated as user text — never dropped silently.
    """
    system_parts: list[str] = []
    anthropic: list[dict] = []
    for message in messages or []:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            if isinstance(content, str) and content:
                system_parts.append(content)
            continue
        if role == "tool":
            text = content if isinstance(content, str) else json.dumps(
                content, ensure_ascii=False, default=str
            )
            _append_anthropic(
                anthropic,
                "user",
                {
                    "type": "tool_result",
                    "tool_use_id": message.get("tool_call_id") or "",
                    "content": text,
                },
            )
            continue
        if role == "assistant":
            blocks: list[dict] = []
            if isinstance(content, str) and content:
                blocks.append({"type": "text", "text": content})
            for call in message.get("tool_calls") or []:
                fn = call.get("function") or {}
                arguments = fn.get("arguments")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments or "{}")
                    except ValueError:
                        arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.get("id") or "",
                        "name": fn.get("name") or "",
                        "input": arguments,
                    }
                )
            _append_anthropic(anthropic, "assistant", blocks)
            continue
        # "user" and anything else: user blocks.
        _append_anthropic(anthropic, "user", _user_content_blocks(content))
    return ("\n\n".join(system_parts) or None, anthropic)


def _anthropic_response_to_model(data: dict) -> ModelResponse:
    """An Anthropic Messages response -> the shared ``ModelResponse``.

    Text blocks join into ``content``; ``tool_use`` blocks become
    ``ToolCall``s with their ``input`` dict; usage maps
    ``input_tokens``/``output_tokens`` onto the OpenAI-style keys the
    runner and the usage recorder already read.
    """
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    thinking_parts: list[str] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and block.get("text"):
            text_parts.append(block["text"])
        elif block.get("type") == "thinking" and block.get("thinking"):
            # Anthropic thinking blocks: the model's reasoning, kept
            # verbatim for the trace (see ModelResponse.reasoning).
            thinking_parts.append(block["thinking"])
        elif block.get("type") == "tool_use":
            arguments = block.get("input") or {}
            if not isinstance(arguments, dict):
                arguments = {}
            tool_calls.append(
                ToolCall(
                    id=block.get("id") or "",
                    name=block.get("name") or "",
                    arguments=arguments,
                )
            )
    usage = data.get("usage") or {}
    model_usage = {
        "prompt_tokens": usage.get("input_tokens") or 0,
        "completion_tokens": usage.get("output_tokens") or 0,
    }
    # Prompt-cache hit rate (P1-12): visible in trace timings when the
    # provider reports a cache read; omitted (not zero) when there was
    # none, so the usage shape stays stable.
    if usage.get("cache_read_input_tokens"):
        model_usage["cache_read_tokens"] = usage["cache_read_input_tokens"]
    return ModelResponse(
        content="\n".join(text_parts) or None,
        tool_calls=tool_calls,
        usage=model_usage,
        reasoning="\n".join(thinking_parts) or None,
    )


class EnvModelClient(_PooledHttpClient, ModelClient):
    """OpenAI-compatible chat-completions client from environment settings."""

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None, max_tokens: int | None = None):
        settings = get_settings()
        self.base_url = (base_url if base_url is not None else settings.llm_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.llm_api_key
        self.model = model if model is not None else settings.llm_model
        self.max_tokens = max_tokens if max_tokens is not None else settings.llm_max_tokens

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
        anything that retrying won't fix. The error carries the HTTP
        status only — never the key, never the response body.
        """
        try:
            # trust_env=False: httpx's default proxy-from-env parsing crashes
            # on this VM's no_proxy (bracketed IPv6 entries like [::1] become
            # the unparseable pattern "all://*[::1]"), and the model endpoint
            # is explicitly configured via LLM_BASE_URL — it must never be
            # silently routed through an ambient egress proxy anyway.
            # The client is pooled on the instance (see
            # ``_PooledHttpClient``): one connection reused across the
            # turn's calls, instead of a fresh TLS handshake per POST.
            client = self._http_client(timeout=timeout)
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
                f"model transport failed: {type(exc).__name__}: {exc}",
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
            # Cap the generation (see config.llm_max_tokens): without it a
            # runaway reply is unbounded latency tail on every round.
            "max_tokens": self.max_tokens,
        }
        if "claude" in (self.model or "").lower():
            # Thinking: Wavespeed's OpenAI-compatible endpoint lists
            # ``include_reasoning`` as a supported parameter for Claude
            # models, and the model does reason (a trivial prompt spent
            # 30 reasoning tokens, verified live 2026-12-07) — but the
            # chat-completions response carries no reasoning text, only
            # a ``signature``. Requesting it is free and future-proof:
            # if the gateway ever returns the text, the capture below
            # picks it up. The model's behaviour is unchanged — it
            # already reasons; this only asks for the text back.
            # Gated to Claude models: other gateways may reject an
            # unknown parameter.
            payload["include_reasoning"] = True
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        # One transient gateway blip (429 / 502 / 503 / 504, timeout,
        # dropped connection) must not kill the turn: retry with
        # exponential backoff, honoring Retry-After. A non-retryable
        # status (400 / 401 / 403 / 404 / 422) fails immediately — the
        # gateway will reject the same request again.
        import time as _time

        _call_started = _time.monotonic()
        data, stats = await _with_retries(
            lambda timeout: self._post_once(payload, timeout=timeout), timeout=timeout
        )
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
        # Reasoning, when the provider returns it separately from the
        # reply. Gateways differ on the field, so capture from every
        # shape: Qwen3-style ``reasoning_content`` on the choice
        # message, a plain ``reasoning`` or ``thinking`` string, or
        # Anthropic-style ``thinking`` blocks inside a list ``content``
        # (whose text blocks are the reply). Captured verbatim for the
        # trace — never modified. A gateway that starts returning the
        # text is picked up without another code change.
        content = choice.get("content")
        thinking_parts: list[str] = []
        if isinstance(content, list):
            text_parts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    text_parts.append(block["text"])
                elif block.get("type") == "thinking" and block.get("thinking"):
                    thinking_parts.append(block["thinking"])
            content = "\n".join(text_parts) or None
        reasoning = (
            choice.get("reasoning_content")
            or choice.get("reasoning")
            or choice.get("thinking")
            or ("\n".join(thinking_parts) or None)
        )
        if reasoning is not None and not isinstance(reasoning, str):
            reasoning = str(reasoning)
        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            usage=data.get("usage") or {},
            seconds=round(_time.monotonic() - _call_started, 3),
            call_stats=stats,
            reasoning=reasoning or None,
        )


class AnthropicModelClient(_PooledHttpClient, ModelClient):
    """Direct Anthropic Messages API client.

    Used only when a direct Anthropic key is configured
    (``ANTHROPIC_API_KEY``) and the effective model is a Claude model.
    The runner still speaks OpenAI shapes — this client translates both
    ways (see ``_openai_messages_to_anthropic`` /
    ``_anthropic_response_to_model``), so the turn coordinator, the
    booking state machine, grounding and the verifier behave identically
    on either path. Anthropic requires ``max_tokens`` on every call.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
    ):
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.anthropic_api_key
        self.base_url = (base_url if base_url is not None else settings.anthropic_base_url).rstrip("/")
        self.model = model if model is not None else settings.llm_model
        self.max_tokens = max_tokens if max_tokens is not None else settings.llm_max_tokens

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.model)

    def _require_configured(self) -> None:
        if not self.configured:
            raise ModelNotConfigured(
                "set ANTHROPIC_API_KEY and a claude model to use the direct Anthropic client"
            )

    async def _post_once(self, payload: dict, *, timeout: float) -> dict:
        """One POST to the Anthropic Messages API (same failure contract
        as ``EnvModelClient._post_once``: retryable vs fatal, status
        only in errors, never the key or the response body)."""
        try:
            # Pooled on the instance (see ``_PooledHttpClient``): one
            # connection reused across the turn's calls.
            client = self._http_client(timeout=timeout)
            response = await client.post(
                f"{self.base_url}/v1/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": _ANTHROPIC_VERSION,
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise _RetryableModelError(
                f"model transport failed: {type(exc).__name__}: {exc}",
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
            logger.warning("clinic.anthropic_http_error status=%s", response.status_code)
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
        system, anthropic_messages = _openai_messages_to_anthropic(messages)
        payload: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": 0.2,
            "messages": anthropic_messages,
        }
        if system:
            # Prompt caching (P2-3): the (stable) system prompt is
            # cached by Anthropic across turns — the ~5k-token prompt
            # is not re-billed in full every round.
            payload["system"] = [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        anthropic_tools = _openai_tools_to_anthropic(tools)
        if anthropic_tools:
            payload["tools"] = anthropic_tools
            payload["tool_choice"] = {"type": "auto"}
        import time as _time

        _call_started = _time.monotonic()
        data, stats = await _with_retries(
            lambda timeout: self._post_once(payload, timeout=timeout), timeout=timeout
        )
        try:
            response = _anthropic_response_to_model(data)
        except (KeyError, TypeError, AttributeError) as exc:
            raise DomainError("model returned no content") from exc
        response.seconds = round(_time.monotonic() - _call_started, 3)
        response.call_stats = stats
        return response


def model_client_for(
    model: str | None,
    *,
    gateway_api_key: str | None = None,
) -> ModelClient:
    """Pick the client for one model id.

    A Claude model with a direct Anthropic key configured goes direct
    (api.anthropic.com); everything else — including Claude through the
    gateway — uses the OpenAI-compatible client with the gateway key.
    ``gateway_api_key`` is the gateway key to use (the per-clinic
    stored key when one exists, else the env ``LLM_API_KEY``);
    ``None`` means the env key. An unconfigured result is
    the loud null client, never a fake one.
    """
    settings = get_settings()
    effective_model = (model or "").strip() or settings.llm_model
    if is_anthropic_model(effective_model) and settings.anthropic_api_key:
        client: ModelClient = AnthropicModelClient(model=effective_model)
        if client.configured:
            return client
    env_client = EnvModelClient(api_key=gateway_api_key, model=effective_model)
    return env_client if env_client.configured else NullModelClient()


def cheap_model_client() -> ModelClient | None:
    """Cheap-model client for FAQ turns (P1-12), or None.

    ``LLM_CHEAP_MODEL`` (env) names the small model FAQs route to
    (single call, no tool loop). Unset = no cheap model configured;
    FAQ turns then use the normal client with a 2-round cap.
    """
    settings = get_settings()
    cheap = (getattr(settings, "llm_cheap_model", "") or "").strip()
    if not cheap:
        return None
    return model_client_for(cheap, gateway_api_key=None)


def default_model_client() -> ModelClient:
    """Env client when configured, else the loud null client.

    This is the PLATFORM fallback. A clinic turn should resolve its
    client through ``llm_keys.model_client_for_tenant`` instead, which
    prefers the clinic's own stored key (``PUT /api/settings/llm-key``)
    and its own model choice (``PATCH /api/agent/config``) and falls
    back to this.
    """
    settings = get_settings()
    return model_client_for(settings.llm_model, gateway_api_key=settings.llm_api_key or None)
