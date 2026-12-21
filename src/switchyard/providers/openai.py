"""Any provider that speaks the OpenAI Chat Completions API: OpenAI itself, Ollama, vLLM."""

import json
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from switchyard.providers.base import Completion, Delta, ProviderError, StreamEvent, StreamUsage
from switchyard.providers.http import error_for_status, iter_sse, transport_errors
from switchyard.schemas import ChatCompletionRequest


def cached_tokens(usage: dict[str, Any]) -> int:
    """OpenAI reports cache hits inside prompt_tokens, in prompt_tokens_details."""
    details = usage.get("prompt_tokens_details") or {}
    return int(details.get("cached_tokens") or 0)


class OpenAICompatibleProvider:
    """Forwards the request nearly as is: the caller's extra fields (tools, seed, response_format)
    reach the provider untouched, and tool calls in the answer come back untouched."""

    def __init__(
        self,
        name: str,
        *,
        base_url: str,
        models: list[str],
        api_key: str | None = None,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.name = name
        self._models = list(models)
        headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers,
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            transport=transport,
        )

    def models(self) -> list[str]:
        return list(self._models)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _body(self, request: ChatCompletionRequest, stream: bool) -> dict[str, Any]:
        body = request.model_dump(exclude_none=True)
        body["stream"] = stream
        if stream:
            # The gateway always needs the usage, whatever the caller asked for.
            body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
        else:
            body.pop("stream_options", None)
        return body

    async def complete(self, request: ChatCompletionRequest) -> Completion:
        with transport_errors(self.name):
            response = await self._client.post("chat/completions", json=self._body(request, False))
        if response.status_code != 200:
            raise error_for_status(self.name, response)
        data = response.json()
        choice = data["choices"][0]
        message = choice.get("message") or {}
        usage = data.get("usage") or {}
        return Completion(
            model=data.get("model") or request.model,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            text=message.get("content"),
            tool_calls=message.get("tool_calls"),
            finish_reason=choice.get("finish_reason") or "stop",
            cache_read_tokens=cached_tokens(usage),
        )

    async def stream(self, request: ChatCompletionRequest) -> AsyncGenerator[StreamEvent, None]:
        built = self._client.build_request(
            "POST", "chat/completions", json=self._body(request, True)
        )
        with transport_errors(self.name):
            response = await self._client.send(built, stream=True)
        try:
            if response.status_code != 200:
                await response.aread()
                raise error_for_status(self.name, response)
            model = request.model
            usage: dict[str, Any] = {}
            with transport_errors(self.name):
                async for _, data in iter_sse(response):
                    if data.strip() == "[DONE]":
                        break
                    chunk = json.loads(data)
                    if "error" in chunk:
                        error = chunk["error"]
                        message = error.get("message") if isinstance(error, dict) else str(error)
                        raise ProviderError(str(message), provider=self.name)
                    model = chunk.get("model") or model
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        delta = {
                            k: v for k, v in (choice.get("delta") or {}).items() if k != "role"
                        }
                        finish = choice.get("finish_reason")
                        if delta or finish:
                            yield Delta(delta, finish)
            yield StreamUsage(
                model=model,
                prompt_tokens=int(usage.get("prompt_tokens", 0)),
                completion_tokens=int(usage.get("completion_tokens", 0)),
                cache_read_tokens=cached_tokens(usage),
            )
        finally:
            await response.aclose()
