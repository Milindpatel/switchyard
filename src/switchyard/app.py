"""The HTTP surface: an OpenAI-compatible API in front of the configured providers."""

import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

from switchyard import __version__, errors
from switchyard.config import Settings
from switchyard.errors import GatewayError
from switchyard.providers import FakeProvider, Provider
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

REQUEST_ID_HEADER = "x-request-id"
PROVIDER_HEADER = "x-switchyard-provider"


def default_providers(settings: Settings) -> list[Provider]:
    return [
        FakeProvider(
            settings.fake_models,
            latency_ms=settings.fake_latency_ms,
            fail_every=settings.fake_fail_every,
        )
    ]


def create_app(
    settings: Settings | None = None, providers: list[Provider] | None = None
) -> FastAPI:
    settings = settings or Settings()
    registry = Registry(providers if providers is not None else default_providers(settings))
    started = int(time.time())

    app = FastAPI(title="switchyard", version=__version__)
    app.state.registry = registry
    errors.install(app)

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
        }

    @app.get("/v1/models")
    async def list_models() -> ModelList:
        return ModelList(
            data=[ModelCard(id=m, created=started, owned_by=p) for m, p in registry.models()]
        )

    @app.post("/v1/chat/completions")
    async def chat_completions(body: ChatCompletionRequest, response: Response) -> ChatCompletion:
        if body.stream:
            raise GatewayError(
                400,
                "Streaming is not supported yet. Send stream=false.",
                code="stream_unsupported",
                param="stream",
            )
        provider = registry.get(body.model)
        if provider is None:
            raise GatewayError(
                404,
                f"The model {body.model!r} does not exist or is not served by this gateway.",
                code="model_not_found",
                param="model",
            )

        result = await provider.complete(body)
        response.headers[PROVIDER_HEADER] = provider.name
        return ChatCompletion(
            id=f"chatcmpl-{uuid.uuid4().hex}",
            created=int(time.time()),
            model=result.model,
            choices=[
                Choice(
                    index=0,
                    message=AssistantMessage(content=result.text),
                    finish_reason=result.finish_reason,
                )
            ],
            usage=Usage(
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                total_tokens=result.prompt_tokens + result.completion_tokens,
            ),
        )

    return app
