"""Who is calling: the gateway key on each request, and what it may use."""

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from switchyard.errors import GatewayError
from switchyard.keys import Caller, KeyStore


def key_from(request: Request) -> str | None:
    """OpenAI SDKs send `Authorization: Bearer`, the Anthropic SDK sends `x-api-key`."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return request.headers.get("x-api-key") or None


async def authenticate(store: KeyStore, request: Request) -> Caller:
    raw = key_from(request)
    if raw is None:
        raise GatewayError(
            401,
            "Missing gateway key. Send it as 'Authorization: Bearer <key>' or 'x-api-key: <key>'.",
            code="missing_api_key",
        )
    caller = await run_in_threadpool(store.authenticate, raw)
    if caller is None:
        raise GatewayError(401, "Invalid, revoked or expired gateway key.", code="invalid_api_key")
    request.state.caller = caller
    return caller


def check_model(caller: Caller | None, model: str) -> None:
    if caller is not None and not caller.may_use(model):
        raise GatewayError(
            403,
            f"This key may not use the model {model!r}.",
            code="model_not_allowed",
            param="model",
        )
