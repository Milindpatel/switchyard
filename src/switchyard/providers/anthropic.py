"""Anthropic's Messages API, two ways.

1. Translation: an OpenAI-format chat completion becomes a Messages request, so an alias can
   fail over between OpenAI and Anthropic models. Text, system prompts, stop sequences,
   streaming and usage are translated; tool calls and images are refused with a clear 400.
2. Pass-through: `/v1/messages` bodies are forwarded byte for byte, so the Anthropic SDK keeps
   thinking, prompt caching, tools and betas. Only the credentials change.
"""

import json
from collections.abc import AsyncGenerator, Mapping
from typing import Any

import httpx

from switchyard.providers.base import Completion, Delta, ProviderError, StreamEvent, StreamUsage
from switchyard.providers.http import error_for_status, iter_sse, transport_errors
from switchyard.schemas import ChatCompletionRequest

ANTHROPIC_VERSION = "2023-06-01"

# Anthropic stop_reason -> OpenAI finish_reason
STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}

# Headers a caller may send that the provider should see. The caller's own x-api-key or
# authorization never leaves the gateway.
PASS_THROUGH_HEADERS = ("anthropic-version", "anthropic-beta", "traceparent", "tracestate")


def passthrough_headers(incoming: Mapping[str, str]) -> dict[str, str]:
    headers = {name: incoming[name] for name in PASS_THROUGH_HEADERS if name in incoming}
    headers.setdefault("anthropic-version", ANTHROPIC_VERSION)
    headers["content-type"] = "application/json"
    return headers


def input_tokens(usage: Mapping[str, Any]) -> int:
    """Everything the model read: fresh input plus cache writes and cache reads."""
    return sum(
        int(usage.get(key) or 0)
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )


def _unsupported(message: str) -> ProviderError:
    return ProviderError(
        message, provider="anthropic", status=400, code="unsupported_for_provider", retryable=False
    )


def to_messages_request(request: ChatCompletionRequest, default_max_tokens: int) -> dict[str, Any]:
    extra = request.model_extra or {}
    if extra.get("tools") or extra.get("tool_choice") or extra.get("functions"):
        raise _unsupported(
            "Tool calls through /v1/chat/completions are not translated for Anthropic models "
            "yet. Use /v1/messages with the Anthropic SDK."
        )

    system: list[str] = []
    messages: list[dict[str, str]] = []
    for message in request.messages:
        if message.role == "tool" or (message.model_extra or {}).get("tool_calls"):
            raise _unsupported("Tool messages are not translated for Anthropic models yet.")
        if isinstance(message.content, list) and any(
            part.get("type") != "text" for part in message.content
        ):
            raise _unsupported("Only text content is translated for Anthropic models.")
        text = message.text()
        if message.role in ("system", "developer"):
            system.append(text)
        elif messages and messages[-1]["role"] == message.role:
            messages[-1]["content"] += "\n\n" + text
        else:
            messages.append({"role": message.role, "content": text})
    if not messages:
        raise _unsupported("Anthropic models need at least one user or assistant message.")

    body: dict[str, Any] = {
        "model": request.model,
        "max_tokens": request.token_limit() or default_max_tokens,
        "messages": messages,
    }
    if system:
        body["system"] = "\n\n".join(system)
    if request.temperature is not None:
        if request.temperature > 1:
            raise _unsupported("Anthropic models take a temperature from 0 to 1.")
        body["temperature"] = request.temperature
    if extra.get("top_p") is not None:
        body["top_p"] = extra["top_p"]
    stop = extra.get("stop")
    if stop:
        body["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    if request.user:
        body["metadata"] = {"user_id": request.user}
    return body


def usage_total(usage: Mapping[str, Any]) -> int:
    return input_tokens(usage) + int(usage.get("output_tokens") or 0)


class StreamUsageTap:
    """Reads token usage out of a Messages stream as it is relayed, without changing it."""

    def __init__(self) -> None:
        self._buffer = b""
        self.prompt = 0
        self.output = 0
        self.seen = False

    @property
    def total(self) -> int:
        return self.prompt + self.output

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while b"\n\n" in self._buffer:
            event, self._buffer = self._buffer.split(b"\n\n", 1)
            for line in event.split(b"\n"):
                if line.startswith(b"data:"):
                    self._read(line[5:].strip())

    def _read(self, raw: bytes) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        if data.get("type") == "message_start":
            usage = (data.get("message") or {}).get("usage") or {}
        elif data.get("type") == "message_delta":
            usage = data.get("usage") or {}
        else:
            return
        self.seen = True
        self.prompt = max(self.prompt, input_tokens(usage))
        self.output = max(self.output, int(usage.get("output_tokens") or 0))


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str,
        models: list[str],
        base_url: str = "https://api.anthropic.com",
        default_max_tokens: int = 4096,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._models = list(models)
        self.default_max_tokens = default_max_tokens
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION},
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            transport=transport,
        )

    def models(self) -> list[str]:
        return list(self._models)

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- translation ---------------------------------------------------------------------

    async def complete(self, request: ChatCompletionRequest) -> Completion:
        body = to_messages_request(request, self.default_max_tokens)
        with transport_errors(self.name):
            response = await self._client.post("v1/messages", json=body)
        if response.status_code != 200:
            raise error_for_status(self.name, response)
        data = response.json()
        text = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if block.get("type") == "text"
        )
        usage = data.get("usage") or {}
        return Completion(
            model=data.get("model") or request.model,
            prompt_tokens=input_tokens(usage),
            completion_tokens=int(usage.get("output_tokens") or 0),
            text=text,
            finish_reason=STOP_REASONS.get(data.get("stop_reason") or "", "stop"),
        )

    async def stream(self, request: ChatCompletionRequest) -> AsyncGenerator[StreamEvent, None]:
        body = {**to_messages_request(request, self.default_max_tokens), "stream": True}
        with transport_errors(self.name):
            response = await self._client.send(
                self._client.build_request("POST", "v1/messages", json=body), stream=True
            )
        try:
            if response.status_code != 200:
                await response.aread()
                raise error_for_status(self.name, response)
            model, prompt, output, finish = request.model, 0, 0, "stop"
            with transport_errors(self.name):
                async for event, raw in iter_sse(response):
                    data = json.loads(raw)
                    kind = event or data.get("type")
                    if kind == "message_start":
                        message = data.get("message") or {}
                        model = message.get("model") or model
                        prompt = input_tokens(message.get("usage") or {})
                        output = int((message.get("usage") or {}).get("output_tokens") or 0)
                    elif kind == "content_block_delta":
                        delta = data.get("delta") or {}
                        if delta.get("type") == "text_delta" and delta.get("text"):
                            yield Delta({"content": delta["text"]})
                    elif kind == "message_delta":
                        reason = (data.get("delta") or {}).get("stop_reason")
                        if reason:
                            finish = STOP_REASONS.get(reason, "stop")
                        usage = data.get("usage") or {}
                        output = int(usage.get("output_tokens") or output)
                        prompt = max(prompt, input_tokens(usage))
                    elif kind == "error":
                        error = data.get("error") or {}
                        overloaded = error.get("type") == "overloaded_error"
                        raise ProviderError(
                            str(error.get("message") or "stream error"),
                            provider=self.name,
                            status=503 if overloaded else 502,
                            code="provider_unavailable" if overloaded else "provider_error",
                        )
                    elif kind == "message_stop":
                        break
            yield Delta({}, finish)
            yield StreamUsage(model=model, prompt_tokens=prompt, completion_tokens=output)
        finally:
            await response.aclose()

    # ---- pass-through --------------------------------------------------------------------

    async def forward(self, body: bytes, headers: Mapping[str, str]) -> httpx.Response:
        with transport_errors(self.name):
            return await self._client.post("v1/messages", content=body, headers=dict(headers))

    async def open_stream(self, body: bytes, headers: Mapping[str, str]) -> httpx.Response:
        built = self._client.build_request(
            "POST", "v1/messages", content=body, headers=dict(headers)
        )
        with transport_errors(self.name):
            return await self._client.send(built, stream=True)
