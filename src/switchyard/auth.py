"""Who is calling: the gateway key on each request, and what it may use."""

import time
from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from switchyard.errors import GatewayError
from switchyard.keys import Caller, KeyStore, hash_key


class KeyCache:
    """Who each recently seen key belongs to, for `ttl_s` seconds.

    The benchmark showed the per-request key lookup was a third of a busy gateway's database
    time. Only keys that were valid are remembered, so a wrong key always reaches the database,
    and an entry never outlives the key's own expiry. Entries are keyed by the key's hash.
    """

    def __init__(
        self, ttl_s: float, clock: Callable[[], float] = time.monotonic, max_entries: int = 10_000
    ) -> None:
        self.ttl_s = ttl_s
        self.clock = clock
        self.max_entries = max_entries
        self._entries: dict[str, tuple[float, Caller]] = {}

    def get(self, digest: str) -> Caller | None:
        entry = self._entries.get(digest)
        if entry is None:
            return None
        until, caller = entry
        if self.clock() >= until or (
            caller.expires_at is not None and caller.expires_at <= datetime.now(UTC)
        ):
            self._entries.pop(digest, None)
            return None
        return caller

    def put(self, digest: str, caller: Caller) -> None:
        if self.ttl_s <= 0:
            return
        if len(self._entries) >= self.max_entries:
            self._entries.clear()  # crude, and only under a flood of distinct valid keys
        self._entries[digest] = (self.clock() + self.ttl_s, caller)


def key_from(request: Request) -> str | None:
    """OpenAI SDKs send `Authorization: Bearer`, the Anthropic SDK sends `x-api-key`."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return request.headers.get("x-api-key") or None


async def authenticate(store: KeyStore, request: Request, cache: KeyCache | None = None) -> Caller:
    raw = key_from(request)
    if raw is None:
        raise GatewayError(
            401,
            "Missing gateway key. Send it as 'Authorization: Bearer <key>' or 'x-api-key: <key>'.",
            code="missing_api_key",
        )
    digest = hash_key(raw)
    caller = cache.get(digest) if cache is not None else None
    if caller is None:
        caller = await run_in_threadpool(store.authenticate, raw)
        if caller is None:
            raise GatewayError(
                401, "Invalid, revoked or expired gateway key.", code="invalid_api_key"
            )
        if cache is not None:
            cache.put(digest, caller)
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
