"""Shared plumbing for providers reached over HTTP: error mapping and server-sent events."""

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from switchyard.providers.base import ProviderError


def upstream_message(response: httpx.Response) -> str:
    """The provider's own error message, from either the OpenAI or the Anthropic error shape."""
    try:
        body: Any = response.json()
    except ValueError:
        return response.text[:300] or response.reason_phrase
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    if isinstance(error, str):
        return error
    return response.text[:300]


def error_for_status(provider: str, response: httpx.Response) -> ProviderError:
    """Turn a provider's non-2xx answer into what the caller should see.

    The provider's 401 or 403 is the gateway's own credential problem, never the caller's, so it
    becomes a 502. A 4xx the provider blames on the request is passed back as a 400 with the
    provider's message. Overload and 5xx answers are retryable on another provider.
    """
    status = response.status_code
    message = upstream_message(response)
    if status == 429:
        return ProviderError(message, provider=provider, status=429, code="rate_limited")
    if status in (401, 403):
        return ProviderError(
            f"the gateway's credentials for this provider were rejected ({status})",
            provider=provider,
            status=502,
            code="provider_auth_failed",
            retryable=False,
        )
    if status == 404:
        return ProviderError(message, provider=provider, status=502, code="provider_not_found")
    if 400 <= status < 500:
        return ProviderError(
            message, provider=provider, status=400, code="provider_rejected", retryable=False
        )
    if status in (503, 529):
        return ProviderError(message, provider=provider, status=503, code="provider_unavailable")
    return ProviderError(message, provider=provider, status=502, code="provider_error")


@contextmanager
def transport_errors(provider: str) -> Iterator[None]:
    """Map network failures to provider errors the caller can act on."""
    try:
        yield
    except httpx.TimeoutException as exc:
        raise ProviderError(
            f"timed out ({type(exc).__name__})", provider=provider, status=504, code="timeout"
        ) from exc
    except httpx.TransportError as exc:
        raise ProviderError(
            f"could not reach the provider ({type(exc).__name__})",
            provider=provider,
            status=502,
            code="provider_unreachable",
        ) from exc


async def iter_sse(response: httpx.Response) -> AsyncIterator[tuple[str | None, str]]:
    """Yield (event, data) pairs from a text/event-stream body."""
    event: str | None = None
    data: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)
