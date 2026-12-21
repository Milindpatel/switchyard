"""The HTTP surface: an OpenAI-compatible API and an Anthropic pass-through in front of the
configured providers."""

import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import StreamingResponse

from switchyard import __version__, errors
from switchyard.auth import authenticate, check_model
from switchyard.config import Settings
from switchyard.errors import GatewayError, error_body
from switchyard.keys import Caller, KeyStore
from switchyard.limits import Permit, RateLimiter, make_redis
from switchyard.providers import (
    AnthropicProvider,
    Delta,
    FakeProvider,
    OpenAICompatibleProvider,
    Provider,
    ProviderError,
    StreamUsage,
)
from switchyard.providers.anthropic import StreamUsageTap, passthrough_headers, usage_total
from switchyard.providers.http import error_for_status
from switchyard.registry import Registry
from switchyard.schemas import (
    AssistantMessage,
    ChatCompletion,
    ChatCompletionRequest,
    Choice,
    ModelCard,
    ModelList,
    Usage,
)
from switchyard.tokens import estimate_body, estimate_prompt

REQUEST_ID_HEADER = "x-request-id"
PROVIDER_HEADER = "x-switchyard-provider"


def default_providers(settings: Settings) -> list[Provider]:
    """Turn on each provider whose models are listed. A real provider without a key is a
    configuration mistake, so it stops start-up rather than failing every request later."""
    timeout = settings.request_timeout_s
    providers: list[Provider] = []
    if settings.fake_models:
        providers.append(
            FakeProvider(
                settings.fake_models,
                latency_ms=settings.fake_latency_ms,
                fail_every=settings.fake_fail_every,
                fail_after_chunks=settings.fake_fail_after_chunks,
            )
        )
    if settings.openai_models:
        if settings.openai_api_key is None:
            raise ValueError("SWITCHYARD_OPENAI_MODELS is set but SWITCHYARD_OPENAI_API_KEY is not")
        providers.append(
            OpenAICompatibleProvider(
                "openai",
                base_url=settings.openai_base_url,
                api_key=settings.openai_api_key.get_secret_value(),
                models=settings.openai_models,
                timeout_s=timeout,
            )
        )
    if settings.anthropic_models:
        if settings.anthropic_api_key is None:
            raise ValueError(
                "SWITCHYARD_ANTHROPIC_MODELS is set but SWITCHYARD_ANTHROPIC_API_KEY is not"
            )
        providers.append(
            AnthropicProvider(
                api_key=settings.anthropic_api_key.get_secret_value(),
                models=settings.anthropic_models,
                base_url=settings.anthropic_base_url,
                default_max_tokens=settings.anthropic_default_max_tokens,
                timeout_s=timeout,
            )
        )
    if settings.ollama_models:
        providers.append(
            OpenAICompatibleProvider(
                "ollama",
                base_url=settings.ollama_base_url,
                models=settings.ollama_models,
                timeout_s=timeout,
            )
        )
    return providers


def sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"


def create_app(
    settings: Settings | None = None,
    providers: list[Provider] | None = None,
    keys: KeyStore | None = None,
    limiter: RateLimiter | None = None,
) -> FastAPI:
    settings = settings or Settings()
    registry = Registry(providers if providers is not None else default_providers(settings))
    store = (keys or KeyStore(settings.database_url)) if settings.require_keys else None
    if limiter is None:
        redis = (
            make_redis(
                settings.redis_url,
                max_connections=settings.redis_max_connections,
                timeout_s=settings.redis_timeout_s,
            )
            if settings.redis_url
            else None
        )
        limiter = RateLimiter(redis, fail_open=settings.rate_limit_fail_open)
    limits = limiter
    started = int(time.time())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        for provider in registry.providers:
            await provider.aclose()
        if store is not None:
            store.engine.dispose()
        if limits.redis is not None:
            await limits.redis.aclose()

    app = FastAPI(title="switchyard", version=__version__, lifespan=lifespan)
    app.state.registry = registry
    app.state.keys = store
    errors.install(app)

    async def current_caller(request: Request) -> Caller | None:
        """The team and key behind the request; None when keys are turned off."""
        if store is None:
            return None
        return await authenticate(store, request)

    def find(model: str) -> Provider:
        provider = registry.get(model)
        if provider is None:
            raise GatewayError(
                404,
                f"The model {model!r} does not exist or is not served by this gateway.",
                code="model_not_found",
                param="model",
            )
        return provider

    @app.middleware("http")
    async def request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Keep a caller's id so one request can be followed across services; otherwise mint one.
        rid = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        request.state.request_id = rid
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = rid
        return response

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "providers": [p.name for p in registry.providers],
            "keys": "required" if store is not None else "off",
        }

    @app.get("/v1/models")
    async def list_models(caller: Caller | None = Depends(current_caller)) -> ModelList:
        return ModelList(
            data=[
                ModelCard(id=m, created=started, owned_by=p)
                for m, p in registry.models()
                if caller is None or caller.may_use(m)
            ]
        )

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        body: ChatCompletionRequest,
        response: Response,
        caller: Caller | None = Depends(current_caller),
    ) -> ChatCompletion | StreamingResponse:
        check_model(caller, body.model)
        provider = find(body.model)
        permit = await limits.acquire(caller, estimate_prompt(body))
        if body.stream:
            return await stream_chat(provider, body, permit)

        try:
            result = await provider.complete(body)
        except BaseException:
            await permit.settle(0)
            raise
        await permit.settle(result.prompt_tokens + result.completion_tokens)
        response.headers[PROVIDER_HEADER] = provider.name
        response.headers.update(permit.headers)
        return ChatCompletion(
            id=f"chatcmpl-{uuid.uuid4().hex}",
            created=int(time.time()),
            model=result.model,
            choices=[
                Choice(
                    index=0,
                    message=AssistantMessage(content=result.text, tool_calls=result.tool_calls),
                    finish_reason=result.finish_reason,
                )
            ],
            usage=Usage(
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                total_tokens=result.prompt_tokens + result.completion_tokens,
            ),
        )

    async def stream_chat(
        provider: Provider, body: ChatCompletionRequest, permit: Permit
    ) -> StreamingResponse:
        events = provider.stream(body)
        # Wait for the provider's first event before answering. A provider that fails before
        # sending anything gets a normal HTTP error, which is the point where failover is safe.
        try:
            first = await anext(events)
        except StopAsyncIteration:
            first = None
        except BaseException:
            await events.aclose()
            await permit.settle(0)
            raise

        cid, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())
        include_usage = bool((body.stream_options or {}).get("include_usage"))

        def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": body.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        async def relay() -> AsyncIterator[str]:
            usage: StreamUsage | None = None
            try:
                yield sse(chunk({"role": "assistant", "content": ""}))
                event = first
                while event is not None:
                    if isinstance(event, Delta):
                        yield sse(chunk(event.delta, event.finish_reason))
                    else:
                        usage = event
                    event = await anext(events, None)
            except ProviderError as exc:
                # Bytes already went out, so the status can't change. Send the error in the
                # stream, as OpenAI does, and stop; the SDK raises it to the caller.
                message = f"Provider {exc.provider} failed mid-stream: {exc}"
                yield sse(error_body(message, "api_error", exc.code))
                return
            finally:
                await events.aclose()
                spent = usage.prompt_tokens + usage.completion_tokens if usage else None
                await permit.settle(spent if spent is not None else permit.reserved)
            if include_usage and usage is not None:
                yield sse(
                    {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": usage.model,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": usage.prompt_tokens,
                            "completion_tokens": usage.completion_tokens,
                            "total_tokens": usage.prompt_tokens + usage.completion_tokens,
                        },
                    }
                )
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            relay(),
            media_type="text/event-stream",
            headers={PROVIDER_HEADER: provider.name, **permit.headers},
        )

    @app.post("/v1/messages", response_model=None)
    async def messages(
        request: Request, caller: Caller | None = Depends(current_caller)
    ) -> Response:
        """Anthropic Messages API, forwarded byte for byte with the gateway's own key."""
        raw = await request.body()
        try:
            body = json.loads(raw)
        except ValueError:
            raise GatewayError(400, "The request body must be JSON.") from None
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            raise GatewayError(400, "model: Field required", param="model")
        check_model(caller, body["model"])
        provider = find(body["model"])
        if not isinstance(provider, AnthropicProvider):
            raise GatewayError(
                400,
                f"The model {body['model']!r} is served by {provider.name}, which does not speak "
                "the Anthropic Messages API. Use /v1/chat/completions for it.",
                param="model",
            )
        headers = passthrough_headers(request.headers)
        permit = await limits.acquire(caller, estimate_body(raw))

        if not body.get("stream"):
            try:
                upstream = await provider.forward(raw, headers)
            except BaseException:
                await permit.settle(0)
                raise
            if upstream.status_code != 200:
                await permit.settle(0)
                return upstream_error(provider, upstream)
            try:
                spent = usage_total(upstream.json().get("usage") or {})
            except (ValueError, AttributeError):
                spent = permit.reserved
            await permit.settle(spent)
            return Response(
                upstream.content,
                media_type="application/json",
                headers={PROVIDER_HEADER: provider.name, **permit.headers},
            )

        try:
            upstream = await provider.open_stream(raw, headers)
        except BaseException:
            await permit.settle(0)
            raise
        if upstream.status_code != 200:
            await upstream.aread()
            await upstream.aclose()
            await permit.settle(0)
            return upstream_error(provider, upstream)
        tap = StreamUsageTap()

        async def relay() -> AsyncIterator[bytes]:
            # aiter_bytes, not aiter_raw: httpx undoes any gzip from the provider, and the
            # gateway's own response carries no content-encoding.
            try:
                async for part in upstream.aiter_bytes():
                    tap.feed(part)
                    yield part
            except httpx.TransportError as exc:
                error = {
                    "type": "error",
                    "error": {"type": "api_error", "message": f"provider stream broke: {exc}"},
                }
                yield f"event: error\ndata: {json.dumps(error)}\n\n".encode()
            finally:
                await upstream.aclose()
                await permit.settle(tap.total if tap.seen else permit.reserved)

        return StreamingResponse(
            relay(),
            media_type="text/event-stream",
            headers={PROVIDER_HEADER: provider.name, **permit.headers},
        )

    def upstream_error(provider: AnthropicProvider, upstream: httpx.Response) -> Response:
        """Pass Anthropic's own error through, except a rejected gateway key, which is the
        gateway's problem and must not look like the caller's."""
        if upstream.status_code in (401, 403):
            raise error_for_status(provider.name, upstream)
        headers = {PROVIDER_HEADER: provider.name}
        if "retry-after" in upstream.headers:
            headers["retry-after"] = upstream.headers["retry-after"]
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            media_type="application/json",
            headers=headers,
        )

    return app
