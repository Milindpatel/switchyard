"""The rate limiter on its own: buckets, atomicity, settling, refill, Redis outages."""

import asyncio

import pytest
from redis.asyncio import Redis

from switchyard.errors import GatewayError
from switchyard.keys import Caller
from switchyard.limits import RateLimited, RateLimiter, buckets_for

pytestmark = pytest.mark.anyio


def caller(
    key_id: int = 1,
    team_rpm: int | None = None,
    team_tpm: int | None = None,
    key_rpm: int | None = None,
    key_tpm: int | None = None,
) -> Caller:
    return Caller(
        team_id=7,
        team="search",
        key_id=key_id,
        key_prefix=f"sy-key{key_id}",
        allowed_models=None,
        team_rpm=team_rpm,
        team_tpm=team_tpm,
        key_rpm=key_rpm,
        key_tpm=key_tpm,
    )


async def level(redis: Redis, bucket: str) -> float:
    value = await redis.hget(bucket, "level")
    assert value is not None
    return float(value)


async def test_no_limits_means_no_redis_at_all() -> None:
    limiter = RateLimiter(None)
    permit = await limiter.acquire(caller(), estimate=10_000)
    assert permit.headers == {}
    await permit.settle(5)
    assert (await limiter.acquire(None, 10)).headers == {}


async def test_requests_per_minute(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    who = caller(key_rpm=3)
    remaining = [
        (await limiter.acquire(who, 1)).headers["x-ratelimit-remaining-requests"] for _ in range(3)
    ]
    assert remaining == ["2", "1", "0"]
    with pytest.raises(RateLimited) as info:
        await limiter.acquire(who, 1)
    # One request refills every 20 s at 3 a minute.
    assert 1 <= info.value.retry_after <= 20
    assert info.value.headers == {"retry-after": str(info.value.retry_after)}
    assert "key sy-key1, requests per minute" in info.value.message


async def test_team_and_key_limits_both_apply(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    a, b = caller(1, team_rpm=5, key_rpm=2), caller(2, team_rpm=5, key_rpm=2)
    await limiter.acquire(a, 1)
    await limiter.acquire(a, 1)
    with pytest.raises(RateLimited, match="key sy-key1"):
        await limiter.acquire(a, 1)
    await limiter.acquire(b, 1)
    await limiter.acquire(b, 1)
    c = caller(3, team_rpm=5, key_rpm=2)
    await limiter.acquire(c, 1)
    with pytest.raises(RateLimited, match="team search"):
        await limiter.acquire(c, 1)


async def test_a_refused_request_takes_nothing(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    who = caller(team_rpm=10, key_tpm=100)
    await limiter.acquire(who, 80)
    with pytest.raises(RateLimited, match="tokens per minute"):
        await limiter.acquire(who, 50)
    # The refused request did not use up a request from the team's bucket.
    assert await level(redis, "sy:rl:team:7:rpm") == pytest.approx(9, abs=0.1)


async def test_settling_corrects_the_estimate(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    who = caller(key_tpm=100)
    permit = await limiter.acquire(who, 10)
    await permit.settle(90)  # the answer was long: 80 more than reserved
    assert await level(redis, "sy:rl:key:1:tpm") == pytest.approx(10, abs=0.5)
    with pytest.raises(RateLimited):
        await limiter.acquire(who, 20)

    permit = await limiter.acquire(who, 5)
    await permit.settle(0)  # the call failed: give the reservation back
    assert await level(redis, "sy:rl:key:1:tpm") == pytest.approx(10, abs=0.5)
    await permit.settle(1000)  # settling twice does nothing
    assert await level(redis, "sy:rl:key:1:tpm") == pytest.approx(10, abs=0.5)


async def test_debt_is_bounded_to_one_minute(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    who = caller(key_tpm=100)
    permit = await limiter.acquire(who, 1)
    await permit.settle(1_000_000)
    assert await level(redis, "sy:rl:key:1:tpm") == pytest.approx(-100, abs=0.5)
    with pytest.raises(RateLimited) as info:
        await limiter.acquire(who, 1)
    assert info.value.retry_after <= 121


async def test_a_request_bigger_than_the_limit_is_413(redis: Redis) -> None:
    with pytest.raises(GatewayError) as info:
        await RateLimiter(redis).acquire(caller(team_tpm=100), 101)
    assert info.value.status == 413
    assert info.value.code == "request_exceeds_limit"


async def test_buckets_refill(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    who = caller(key_rpm=6000)  # 100 a second
    for _ in range(6000 // 100):
        await limiter.acquire(who, 1)
    await redis.hset("sy:rl:key:1:rpm", mapping={"level": "0"})
    with pytest.raises(RateLimited):
        await limiter.acquire(who, 1)
    await asyncio.sleep(0.1)
    await limiter.acquire(who, 1)


async def test_headers_report_the_tightest_bucket(redis: Redis) -> None:
    permit = await RateLimiter(redis).acquire(
        caller(team_rpm=100, key_rpm=10, team_tpm=1000, key_tpm=50), 20
    )
    assert permit.headers == {
        "x-ratelimit-limit-requests": "10",
        "x-ratelimit-remaining-requests": "9",
        "x-ratelimit-limit-tokens": "50",
        "x-ratelimit-remaining-tokens": "30",
    }


def test_bucket_names() -> None:
    names = [b.key for b in buckets_for(caller(team_rpm=1, team_tpm=1, key_rpm=1, key_tpm=1))]
    assert names == ["sy:rl:team:7:rpm", "sy:rl:team:7:tpm", "sy:rl:key:1:rpm", "sy:rl:key:1:tpm"]


async def test_redis_outage_fails_open_or_closed() -> None:
    down = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    who = caller(key_rpm=1)
    permit = await RateLimiter(down, fail_open=True).acquire(who, 1)
    assert permit.headers == {}
    with pytest.raises(GatewayError) as info:
        await RateLimiter(down, fail_open=False).acquire(who, 1)
    assert info.value.status == 503 and info.value.code == "rate_limiter_unavailable"
    await down.aclose()
