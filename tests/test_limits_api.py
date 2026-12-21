"""Rate limits through the HTTP surface, both SDKs, streams, and a burst of parallel calls."""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator

import httpx
import openai
import pytest
from redis.asyncio import Redis

from switchyard.app import create_app
from switchyard.config import Settings
from switchyard.keys import KeyStore
from switchyard.limits import RateLimiter, make_redis
from switchyard.providers import AnthropicProvider, FakeProvider
from tests.mock_upstream import Upstream, anthropic_message, anthropic_stream

pytestmark = pytest.mark.anyio

ASK = {"model": "fake-small", "messages": [{"role": "user", "content": "hello there"}]}


@pytest.fixture
async def gateway(store: KeyStore, redis: Redis) -> AsyncIterator[httpx.AsyncClient]:
    def answer(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            return httpx.Response(
                200,
                content=anthropic_stream(["Hel", "lo"]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json=anthropic_message("hello"))

    claude = AnthropicProvider(
        api_key="sk-ant-gateway",
        models=["claude-test"],
        base_url="https://api.anthropic.test",
        transport=Upstream(answer).transport(),
    )
    app = create_app(
        Settings(), providers=[FakeProvider(), claude], keys=store, limiter=RateLimiter(redis)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


def key(store: KeyStore, **limits: int) -> dict[str, str]:
    store.create_team("search")
    raw, _ = store.create_key("search", **limits)  # type: ignore[arg-type]
    return {"authorization": f"Bearer {raw}"}


async def test_429_with_retry_after(gateway: httpx.AsyncClient, store: KeyStore) -> None:
    headers = key(store, rpm=2)
    first = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    assert first.status_code == 200
    assert first.headers["x-ratelimit-limit-requests"] == "2"
    assert first.headers["x-ratelimit-remaining-requests"] == "1"
    assert (await gateway.post("/v1/chat/completions", json=ASK, headers=headers)).is_success
    r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limit_exceeded"
    assert 1 <= int(r.headers["retry-after"]) <= 30


async def test_unlimited_keys_never_touch_redis(
    gateway: httpx.AsyncClient, store: KeyStore, redis: Redis
) -> None:
    headers = key(store)
    for _ in range(5):
        r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
        assert r.status_code == 200 and "x-ratelimit-limit-requests" not in r.headers
    assert await redis.keys("sy:rl:*") == []


async def test_openai_sdk_sees_a_rate_limit_error(
    gateway: httpx.AsyncClient, store: KeyStore
) -> None:
    raw = key(store, rpm=1)["authorization"].removeprefix("Bearer ")
    sdk = openai.AsyncOpenAI(
        base_url="http://testserver/v1", api_key=raw, http_client=gateway, max_retries=0
    )
    await sdk.chat.completions.create(**ASK)  # type: ignore[call-overload]
    with pytest.raises(openai.RateLimitError):
        await sdk.chat.completions.create(**ASK)  # type: ignore[call-overload]


async def tokens_left(redis: Redis, bucket: str = "sy:rl:key:1:tpm") -> float:
    value = await redis.hget(bucket, "level")
    assert value is not None
    return float(value)


async def test_tokens_are_settled_with_the_real_usage(
    gateway: httpx.AsyncClient, store: KeyStore, redis: Redis
) -> None:
    # A small bucket refills slowly (1,000 a minute is under 2 tokens per 100 ms), so the
    # levels below are exact to within a token or two however slow the machine is.
    headers = key(store, tpm=1000)
    r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    used = r.json()["usage"]["total_tokens"]
    assert await tokens_left(redis) == pytest.approx(1000 - used, abs=3)

    r = await gateway.post("/v1/chat/completions", json={**ASK, "stream": True}, headers=headers)
    assert r.status_code == 200
    # The streamed answer is the same text, so it costs the same.
    assert await tokens_left(redis) == pytest.approx(1000 - 2 * used, abs=3)


async def test_a_failed_call_gives_its_tokens_back(store: KeyStore, redis: Redis) -> None:
    app = create_app(
        Settings(),
        providers=[FakeProvider(fail_every=1)],
        keys=store,
        limiter=RateLimiter(redis),
    )
    headers = key(store, tpm=1000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (
            await client.post("/v1/chat/completions", json=ASK, headers=headers)
        ).status_code == 503
        r = await client.post("/v1/chat/completions", json={**ASK, "stream": True}, headers=headers)
        assert r.status_code == 503
    assert await tokens_left(redis) == pytest.approx(1000, abs=1)


async def test_anthropic_pass_through_is_limited_and_settled(
    gateway: httpx.AsyncClient, store: KeyStore, redis: Redis
) -> None:
    raw = key(store, rpm=2, tpm=1000)["authorization"].removeprefix("Bearer ")
    headers = {"x-api-key": raw, "anthropic-version": "2023-06-01"}
    body = {
        "model": "claude-test",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hi"}],
    }

    r = await gateway.post("/v1/messages", json=body, headers=headers)
    assert r.status_code == 200
    # The mock reports 20 input + 5 cache writes + 100 cache reads + 8 output.
    assert await tokens_left(redis) == pytest.approx(1000 - 133, abs=3)

    r = await gateway.post("/v1/messages", json={**body, "stream": True}, headers=headers)
    assert r.status_code == 200 and "message_stop" in r.text
    # Streamed: 20 input + 100 cache reads + 2 output, read from the relayed events.
    assert await tokens_left(redis) == pytest.approx(1000 - 133 - 122, abs=3)

    r = await gateway.post("/v1/messages", json=body, headers=headers)
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "rate_limit_error"
    assert "retry-after" in r.headers


async def test_too_big_for_the_limit_is_413(gateway: httpx.AsyncClient, store: KeyStore) -> None:
    headers = key(store, tpm=10)
    long = {**ASK, "messages": [{"role": "user", "content": "x" * 400}]}
    r = await gateway.post("/v1/chat/completions", json=long, headers=headers)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "request_exceeds_limit"


async def test_a_burst_of_parallel_requests_gets_exactly_the_limit(
    gateway: httpx.AsyncClient, store: KeyStore
) -> None:
    headers = key(store, rpm=50)
    start = time.monotonic()
    responses = await asyncio.gather(
        *(gateway.post("/v1/chat/completions", json=ASK, headers=headers) for _ in range(300))
    )
    elapsed = time.monotonic() - start
    statuses = [r.status_code for r in responses]
    # The bucket holds 50 and refills one request every 1.2 s, so a burst that takes a few
    # seconds may fairly let one or two more through. Never more than that.
    refilled = int(elapsed * 50 / 60)
    assert 50 <= statuses.count(200) <= 50 + refilled
    assert statuses.count(429) == 300 - statuses.count(200)


@pytest.mark.skipif(
    not os.environ.get("SWITCHYARD_TEST_REDIS_URL"), reason="needs a real Redis connection pool"
)
async def test_a_full_pool_makes_a_burst_wait_not_fail_open(store: KeyStore) -> None:
    # Two connections for 200 parallel requests: most wait their turn. With a one-second pool
    # wait on a slow machine they gave up, the limiter failed open and the burst got through.
    small = make_redis(os.environ["SWITCHYARD_TEST_REDIS_URL"], max_connections=2)
    await small.flushdb()
    app = create_app(Settings(), providers=[FakeProvider()], keys=store, limiter=RateLimiter(small))
    headers = key(store, rpm=20)
    start = time.monotonic()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        responses = await asyncio.gather(
            *(client.post("/v1/chat/completions", json=ASK, headers=headers) for _ in range(200))
        )
    refilled = int((time.monotonic() - start) * 20 / 60)
    assert 20 <= [r.status_code for r in responses].count(200) <= 20 + refilled
    await small.flushdb()
    await small.aclose()
