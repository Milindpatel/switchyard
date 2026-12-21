"""Rate limits: token buckets in Redis, per team and per key, on requests and tokens a minute.

Each limit is a bucket that holds up to a minute's allowance and refills continuously. A request
takes one from every request bucket that applies and an estimate of its prompt from every token
bucket, all in one Lua script, so the check and the take are atomic across any number of gateway
replicas: either every bucket has room and all are charged, or none is. Time comes from Redis
itself, so replicas with drifting clocks agree.

Tokens are only known once the provider answers, so a request reserves an estimate and settles
the difference afterwards. A long answer can push a bucket below zero; the next request then
waits until it refills. The bucket never goes below minus one minute's allowance.
"""

import logging
import math
from dataclasses import dataclass, field
from typing import Literal

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from switchyard.errors import GatewayError
from switchyard.keys import Caller
from switchyard.metrics import Metrics

log = logging.getLogger("switchyard.limits")

ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local levels = {}
local wait, blocker = 0, 0
for i = 1, #KEYS do
  local cap = tonumber(ARGV[2 * i - 1])
  local cost = tonumber(ARGV[2 * i])
  if cost > cap then return {-1, 0, i} end
  local rate = cap / 60000
  local state = redis.call('HMGET', KEYS[i], 'level', 'ts')
  local level, ts = tonumber(state[1]), tonumber(state[2])
  if level == nil then level, ts = cap, now end
  level = math.min(cap, level + math.max(0, now - ts) * rate)
  levels[i] = level
  if level < cost then
    local need = math.ceil((cost - level) / rate)
    if need > wait then wait, blocker = need, i end
  end
end
if wait > 0 then return {0, wait, blocker} end
local out = {1, 0, 0}
for i = 1, #KEYS do
  local cap = tonumber(ARGV[2 * i - 1])
  local level = levels[i] - tonumber(ARGV[2 * i])
  redis.call('HSET', KEYS[i], 'level', tostring(level), 'ts', now)
  redis.call('PEXPIRE', KEYS[i], math.ceil((cap - level) / (cap / 60000)) + 1000)
  out[#out + 1] = math.floor(level)
end
return out
"""

SETTLE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
for i = 1, #KEYS do
  local cap = tonumber(ARGV[2 * i - 1])
  local delta = tonumber(ARGV[2 * i])
  local rate = cap / 60000
  local state = redis.call('HMGET', KEYS[i], 'level', 'ts')
  local level, ts = tonumber(state[1]), tonumber(state[2])
  if level == nil then level, ts = cap, now end
  level = math.min(cap, level + math.max(0, now - ts) * rate) - delta
  level = math.max(-cap, math.min(cap, level))
  redis.call('HSET', KEYS[i], 'level', tostring(level), 'ts', now)
  redis.call('PEXPIRE', KEYS[i], math.ceil((cap - level) / rate) + 1000)
end
return 1
"""


def make_redis(
    url: str,
    *,
    max_connections: int = 100,
    timeout_s: float = 1.0,
    pool_timeout_s: float = 10.0,
) -> Redis:
    """A client whose pool makes a burst wait for a free connection instead of failing.

    redis-py's default pool raises "Too many connections" once it is full, and with a limiter
    that fails open that would wave a burst straight through: the moment limits matter most.
    Short socket timeouts keep an outage from stalling every request. The wait for a free
    connection is separate and longer: a full pool means load, not an outage, and giving up
    after a second would fail open under exactly the burst the limits are there for.
    """
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=pool_timeout_s,
        socket_timeout=timeout_s,
        socket_connect_timeout=timeout_s,
    )
    return Redis(connection_pool=pool)


@dataclass(frozen=True)
class Bucket:
    key: str
    label: str  # for people: "team search, tokens per minute"
    capacity: int
    kind: Literal["requests", "tokens"]


def buckets_for(caller: Caller | None, prefix: str = "sy:rl") -> list[Bucket]:
    if caller is None:
        return []
    candidates: list[tuple[str, str, int | None, Literal["requests", "tokens"]]] = [
        (f"team:{caller.team_id}", f"team {caller.team}", caller.team_rpm, "requests"),
        (f"team:{caller.team_id}", f"team {caller.team}", caller.team_tpm, "tokens"),
        (f"key:{caller.key_id}", f"key {caller.key_prefix}", caller.key_rpm, "requests"),
        (f"key:{caller.key_id}", f"key {caller.key_prefix}", caller.key_tpm, "tokens"),
    ]
    return [
        Bucket(
            f"{prefix}:{scope}:{'rpm' if kind == 'requests' else 'tpm'}",
            f"{who}, {kind} per minute",
            cap,
            kind,
        )
        for scope, who, cap, kind in candidates
        if cap is not None
    ]


@dataclass
class Permit:
    """What one request took. Settle it once with the real token count."""

    limiter: "RateLimiter | None" = None
    token_buckets: list[Bucket] = field(default_factory=list)
    reserved: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    settled: bool = False

    async def settle(self, actual_tokens: int) -> None:
        if self.settled:
            return
        self.settled = True
        delta = actual_tokens - self.reserved
        if self.limiter is None or not self.token_buckets or delta == 0:
            return
        await self.limiter.settle(self.token_buckets, delta)


class RateLimiter:
    def __init__(self, redis: Redis | None, *, fail_open: bool = True) -> None:
        self.redis = redis
        self.fail_open = fail_open
        self.metrics: Metrics | None = None
        self._acquire = redis.register_script(ACQUIRE) if redis is not None else None
        self._settle = redis.register_script(SETTLE) if redis is not None else None

    async def acquire(self, caller: Caller | None, estimate: int) -> Permit:
        buckets = buckets_for(caller)
        if not buckets:
            return Permit()  # nobody to limit: no Redis round trip at all
        costs = [1 if b.kind == "requests" else estimate for b in buckets]
        try:
            if self._acquire is None:
                raise RedisError("no Redis URL is configured")
            result = await self._acquire(
                keys=[b.key for b in buckets],
                args=[v for b, c in zip(buckets, costs, strict=True) for v in (b.capacity, c)],
            )
        except RedisError as exc:
            if self.metrics is not None:
                self.metrics.limiter_unavailable.labels("rate limits").inc()
            if self.fail_open:
                log.warning("rate limiter unavailable, letting the request through: %s", exc)
                return Permit()
            raise GatewayError(
                503,
                "The rate limiter is unavailable, so the gateway is refusing requests.",
                type="api_error",
                code="rate_limiter_unavailable",
            ) from exc

        status, wait_ms, index = int(result[0]), int(result[1]), int(result[2])
        if status == -1:
            bucket = buckets[index - 1]
            raise GatewayError(
                413,
                f"This request needs about {estimate} tokens, more than {bucket.label} allows "
                f"({bucket.capacity}). Send a shorter request or raise the limit.",
                code="request_exceeds_limit",
            )
        if status == 0:
            bucket = buckets[index - 1]
            seconds = max(1, math.ceil(wait_ms / 1000))
            raise RateLimited(
                f"Rate limit reached for {bucket.label} (limit {bucket.capacity}). "
                f"Try again in {seconds} s.",
                retry_after=seconds,
            )

        remaining = [int(v) for v in result[3:]]
        return Permit(
            limiter=self,
            token_buckets=[b for b in buckets if b.kind == "tokens"],
            reserved=estimate,
            headers=limit_headers(buckets, remaining),
        )

    async def settle(self, buckets: list[Bucket], delta: int) -> None:
        if self._settle is None:
            return
        try:
            await self._settle(
                keys=[b.key for b in buckets],
                args=[v for b in buckets for v in (b.capacity, delta)],
            )
        except RedisError as exc:
            # The answer has been served; losing one correction is better than failing it.
            log.warning("could not settle token usage: %s", exc)


class RateLimited(GatewayError):
    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(
            429,
            message,
            type="rate_limit_error",
            code="rate_limit_exceeded",
            headers={"retry-after": str(retry_after)},
        )
        self.retry_after = retry_after


def limit_headers(buckets: list[Bucket], remaining: list[int]) -> dict[str, str]:
    """OpenAI-style headers for the tightest request and token bucket."""
    headers: dict[str, str] = {}
    for kind in ("requests", "tokens"):
        pairs = [(r, b) for r, b in zip(remaining, buckets, strict=True) if b.kind == kind]
        if pairs:
            left, bucket = min(pairs, key=lambda p: p[0])
            headers[f"x-ratelimit-limit-{kind}"] = str(bucket.capacity)
            headers[f"x-ratelimit-remaining-{kind}"] = str(max(0, left))
    return headers
