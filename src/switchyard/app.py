"""The HTTP surface: an OpenAI-compatible API and an Anthropic pass-through in front of the
configured providers."""

import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import StreamingResponse

from switchyard import __version__, errors
from switchyard.auth import authenticate, check_model
from switchyard.budgets import BudgetGuard
from switchyard.config import Settings
from switchyard.errors import GatewayError, error_body
from switchyard.keys import Caller, KeyStore
from switchyard.limits import RateLimiter, make_redis
from switchyard.meter import Meter, Ticket
from switchyard.pricing import PriceTable
from switchyard.providers import (
    AnthropicProvider,
    Completion,
    Delta,
    FakeProvider,
    OpenAICompatibleProvider,
    Provider,
    ProviderError,
    StreamEvent,
    StreamUsage,
)
from switchyard.providers.anthropic import StreamUsageTap, passthrough_headers, token_usage
from switchyard.providers.http import error_for_status
from switchyard.registry import Registry
from switchyard.routing import Outcome, RetryPolicy, Route, Router, Target, load_aliases
from switchyard.schemas import (
    AssistantMessage,
    ChatCompletion,
    ChatCompletionRequest,
    Choice,
    ModelCard,
    ModelList,
    Usage,
)
from switchyard.tokens import TokenUsage, estimate_body, estimate_prompt

REQUEST_ID_HEADER = "x-request-id"
PROVIDER_HEADER = "x-switchyard-provider"
MODEL_HEADER = "x-switchyard-model"
ATTEMPTS_HEADER = "x-switchyard-attempts"


class Refused(ProviderError):
    """A pass-through call the provider refused with a status worth retrying elsewhere. It keeps
    the provider's own response, which goes back to the caller if no other target answers."""

    def __init__(self, error: ProviderError, response: httpx.Response) -> None:
        super().__init__(str(error), provider=error.provider, status=error.status, code=error.code)
        self.response = response


def served(outcome: Outcome[Any]) -> dict[str, str]:
    return {
        PROVIDER_HEADER: outcome.target.provider.name,
        MODEL_HEADER: outcome.target.model,
        ATTEMPTS_HEADER: str(outcome.attempts),
    }


def build_router(settings: Settings, registry: Registry) -> Router:
    policy = RetryPolicy(
        attempts_per_target=settings.retry_attempts_per_target,
        max_attempts=settings.retry_max_attempts,
        backoff_ms=settings.retry_backoff_ms,
        breaker_threshold=settings.breaker_failure_threshold,
        breaker_open_s=settings.breaker_open_s,
    )
    return Router(registry, load_aliases(settings.routes_file), policy)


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
                faults=settings.fake_faults,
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
    budgets: BudgetGuard | None = None,
    router: Router | None = None,
) -> FastAPI:
    settings = settings or Settings()
    if router is None:
        registry = Registry(providers if providers is not None else default_providers(settings))
        router = build_router(settings, registry)
    registry = router.registry
    routes = router
    store = (keys or KeyStore(settings.database_url)) if settings.require_keys else None
    if limiter is None:
        redis = (
            make_redis(
                settings.redis_url,
                max_connections=settings.redis_max_connections,
                timeout_s=settings.redis_timeout_s,
                pool_timeout_s=settings.redis_pool_timeout_s,
            )
            if settings.redis_url
            else None
        )
        limiter = RateLimiter(redis, fail_open=settings.rate_limit_fail_open)
    limits = limiter
    prices = PriceTable.load(settings.prices_file)
    if budgets is None:
        budgets = BudgetGuard(
            limits.redis,
            store,
            prices,
            default_output_tokens=settings.budget_default_output_tokens,
        )
    meter = Meter(limits, budgets, budgets.prices, store)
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
    app.state.router = routes
    app.state.keys = store
    errors.install(app)

    async def current_caller(request: Request) -> Caller | None:
        """The team and key behind the request; None when keys are turned off."""
        if store is None:
            return None
        return await authenticate(store, request)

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
            "aliases": sorted(routes.routes),
            "circuits": routes.circuits(),
            "keys": "required" if store is not None else "off",
        }

    @app.get("/v1/models")
    async def list_models(caller: Caller | None = Depends(current_caller)) -> ModelList:
        names = registry.models() + [(alias, "switchyard") for alias in sorted(routes.routes)]
        return ModelList(
            data=[
                ModelCard(id=m, created=started, owned_by=p)
                for m, p in names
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
        route = routes.resolve(body.model)
        ticket = await meter.start(
            caller, body.model, route.models, estimate_prompt(body), body.token_limit()
        )
        if body.stream:
            return await stream_chat(route, body, ticket)

        async def attempt(target: Target) -> Completion:
            return await target.provider.complete(body.model_copy(update={"model": target.model}))

        try:
            outcome = await routes.run(route, attempt, timeout_s=settings.request_timeout_s)
        except BaseException:
            await ticket.refund()
            raise
        result = outcome.value
        ticket.served_by(outcome.target.provider.name, outcome.target.model)
        await ticket.finish(
            TokenUsage(
                prompt=result.prompt_tokens,
                completion=result.completion_tokens,
                cache_read=result.cache_read_tokens,
                cache_write=result.cache_write_tokens,
            ),
            result.model,
        )
        response.headers.update(served(outcome))
        response.headers.update(ticket.headers)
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

    Opened = tuple[AsyncGenerator[StreamEvent, None], StreamEvent | None]

    async def stream_chat(
        route: Route, body: ChatCompletionRequest, ticket: Ticket
    ) -> StreamingResponse:
        async def attempt(target: Target) -> Opened:
            # An attempt lasts until the provider's first event. A provider that fails before
            # sending anything can be retried elsewhere: the caller hasn't seen a byte yet.
            events = target.provider.stream(body.model_copy(update={"model": target.model}))
            try:
                first = await anext(events)
            except StopAsyncIteration:
                return events, None
            except BaseException:
                await events.aclose()
                raise
            return events, first

        try:
            outcome = await routes.run(route, attempt, timeout_s=settings.first_byte_timeout_s)
        except BaseException:
            await ticket.refund()
            raise
        events, first = outcome.value
        target = outcome.target
        ticket.served_by(target.provider.name, target.model)

        cid, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())
        include_usage = bool((body.stream_options or {}).get("include_usage"))

        def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": target.model,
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
                # Bytes already went out, so the status can't change and a retry would send a
                # second answer after half of the first. Report it in the stream, as OpenAI
                # does, count it against the provider, and stop.
                routes.failed(target)
                message = f"Provider {exc.provider} failed mid-stream: {exc}"
                yield sse(error_body(message, "api_error", exc.code))
                return
            finally:
                await events.aclose()
                if usage is None:
                    await ticket.keep()
                else:
                    tokens = TokenUsage(
                        prompt=usage.prompt_tokens,
                        completion=usage.completion_tokens,
                        cache_read=usage.cache_read_tokens,
                        cache_write=usage.cache_write_tokens,
                    )
                    await ticket.finish(tokens, usage.model)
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
            headers={**served(outcome), **ticket.headers},
        )

    @app.post("/v1/messages", response_model=None)
    async def messages(
        request: Request, caller: Caller | None = Depends(current_caller)
    ) -> Response:
        """Anthropic Messages API, forwarded byte for byte with the gateway's own key. An alias
        fails over between its Anthropic targets; only the model field is rewritten for them."""
        raw = await request.body()
        try:
            body = json.loads(raw)
        except ValueError:
            raise GatewayError(400, "The request body must be JSON.") from None
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            raise GatewayError(400, "model: Field required", param="model")
        asked: str = body["model"]
        check_model(caller, asked)
        full = routes.resolve(asked)
        route = Route(
            asked,
            tuple(t for t in full.targets if isinstance(t.provider, AnthropicProvider)),
            alias=full.alias,
        )
        if not route.targets:
            raise GatewayError(
                400,
                f"The model {asked!r} is served by {full.targets[0].provider.name}, which does "
                "not speak the Anthropic Messages API. Use /v1/chat/completions for it.",
                param="model",
            )
        headers = passthrough_headers(request.headers)
        max_tokens = body.get("max_tokens")
        ticket = await meter.start(
            caller,
            asked,
            route.models,
            estimate_body(raw),
            max_tokens if isinstance(max_tokens, int) else None,
        )

        def payload(target: Target) -> bytes:
            if target.model == asked:
                return raw
            return json.dumps({**body, "model": target.model}).encode()

        def anthropic(target: Target) -> AnthropicProvider:
            assert isinstance(target.provider, AnthropicProvider)
            return target.provider

        def check(target: Target, upstream: httpx.Response) -> None:
            """Turn a refusal worth retrying into an error the router acts on. Anything else
            (an answer, or a bad request every provider would refuse) goes back as it is."""
            if upstream.status_code == 200:
                return
            error = error_for_status(target.provider.name, upstream)
            if upstream.status_code in (401, 403):
                raise error  # the gateway's own key, never the caller's problem
            if error.retryable:
                raise Refused(error, upstream)

        if not body.get("stream"):

            async def forward(target: Target) -> httpx.Response:
                upstream = await anthropic(target).forward(payload(target), headers)
                check(target, upstream)
                return upstream

            try:
                outcome = await routes.run(route, forward, timeout_s=settings.request_timeout_s)
            except Refused as exc:
                await ticket.refund()
                return upstream_error(exc.provider, exc.response)
            except BaseException:
                await ticket.refund()
                raise
            upstream = outcome.value
            if upstream.status_code != 200:
                await ticket.refund()
                return upstream_error(outcome.target.provider.name, upstream)
            ticket.served_by(outcome.target.provider.name, outcome.target.model)
            try:
                answer = upstream.json()
                usage = token_usage(answer.get("usage") or {})
            except (ValueError, AttributeError):
                await ticket.keep()
            else:
                await ticket.finish(usage, answer.get("model"))
            return Response(
                upstream.content,
                media_type="application/json",
                headers={**served(outcome), **ticket.headers},
            )

        async def open_stream(target: Target) -> httpx.Response:
            upstream = await anthropic(target).open_stream(payload(target), headers)
            if upstream.status_code != 200:
                try:
                    await upstream.aread()
                finally:
                    await upstream.aclose()
            check(target, upstream)
            return upstream

        try:
            outcome = await routes.run(route, open_stream, timeout_s=settings.first_byte_timeout_s)
        except Refused as exc:
            await ticket.refund()
            return upstream_error(exc.provider, exc.response)
        except BaseException:
            await ticket.refund()
            raise
        upstream = outcome.value
        if upstream.status_code != 200:
            await ticket.refund()
            return upstream_error(outcome.target.provider.name, upstream)
        target = outcome.target
        ticket.served_by(target.provider.name, target.model)
        tap = StreamUsageTap()

        async def relay() -> AsyncIterator[bytes]:
            # aiter_bytes, not aiter_raw: httpx undoes any gzip from the provider, and the
            # gateway's own response carries no content-encoding.
            try:
                async for part in upstream.aiter_bytes():
                    tap.feed(part)
                    yield part
            except httpx.TransportError as exc:
                routes.failed(target)
                error = {
                    "type": "error",
                    "error": {"type": "api_error", "message": f"provider stream broke: {exc}"},
                }
                yield f"event: error\ndata: {json.dumps(error)}\n\n".encode()
            finally:
                await upstream.aclose()
                if tap.finished:
                    await ticket.finish(tap.usage, tap.model)
                else:
                    await ticket.keep()

        return StreamingResponse(
            relay(),
            media_type="text/event-stream",
            headers={**served(outcome), **ticket.headers},
        )

    def upstream_error(provider: str, upstream: httpx.Response) -> Response:
        """Pass Anthropic's own error through, except a rejected gateway key, which is the
        gateway's problem and must not look like the caller's."""
        if upstream.status_code in (401, 403):
            raise error_for_status(provider, upstream)
        headers = {PROVIDER_HEADER: provider}
        if "retry-after" in upstream.headers:
            headers["retry-after"] = upstream.headers["retry-after"]
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            media_type="application/json",
            headers=headers,
        )

    return app
