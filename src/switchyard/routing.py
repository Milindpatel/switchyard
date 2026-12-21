"""Routing and failover: which provider answers a request, and what happens when it fails.

A request names a model or an alias. An alias maps to an ordered list of provider and model
pairs, read from a TOML file at start-up:

    [aliases]
    fast = ["openai/gpt-4.1-mini", "ollama/llama3.2"]

A plain model name is a route of one. The router tries each target in order: a timeout or a
5xx is retried once on the same target after a short backoff, a 429 moves straight to the next
target, and a bad request (a 4xx the provider blames on the request) is returned at once,
because every other provider would refuse it too.

Retrying is only safe before the caller has seen a byte. For a stream, an attempt ends at the
provider's first event; a stream that breaks after that is reported in the stream, never
retried, because the caller already has half an answer.

Each provider has a circuit breaker. After `threshold` failures in a row it opens and the router
skips that provider; after `open_s` seconds it lets one request through as a probe (half-open),
which closes the circuit on success or opens it again on failure. Breakers live in each gateway
process: every replica learns a provider is down from its own traffic, within a few requests.
"""

import asyncio
import logging
import math
import random
import time
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from opentelemetry.trace import NoOpTracer, SpanKind, Status, StatusCode, Tracer

from switchyard.errors import GatewayError
from switchyard.providers.base import Provider, ProviderError
from switchyard.registry import Registry

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Target:
    provider: Provider
    model: str

    @property
    def label(self) -> str:
        return f"{self.provider.name}/{self.model}"


@dataclass(frozen=True)
class Route:
    name: str  # what the caller asked for: an alias or a model
    targets: tuple[Target, ...]
    alias: bool = False

    @property
    def models(self) -> list[str]:
        return [t.model for t in self.targets]


def load_aliases(path: str | Path | None) -> dict[str, list[str]]:
    """Read `[aliases]` from a routes file; no file means no aliases."""
    if path is None:
        return {}
    data = tomllib.loads(Path(path).read_text())
    unknown = set(data) - {"aliases"}
    if unknown:
        raise ValueError(f"routes file {path}: unknown sections {sorted(unknown)}")
    aliases = data.get("aliases") or {}
    for name, targets in aliases.items():
        if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
            raise ValueError(f'alias {name!r} must be a list of "provider/model" strings')
    return dict(aliases)


class Circuit(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class Breaker:
    threshold: int
    open_s: float
    clock: Callable[[], float] = time.monotonic
    state: Circuit = Circuit.CLOSED
    failures: int = 0
    opened_at: float = 0.0
    probing: bool = False
    opens: int = 0  # times the circuit has opened, for the metrics

    def allow(self) -> bool:
        """May a request try this provider now? In half-open, only one probe at a time."""
        if self.state is Circuit.OPEN:
            if self.clock() - self.opened_at < self.open_s:
                return False
            self.state = Circuit.HALF_OPEN
        if self.state is Circuit.HALF_OPEN:
            if self.probing:
                return False
            self.probing = True
        return True

    def success(self) -> None:
        if self.state is not Circuit.CLOSED:
            log.info("circuit closed again after a successful probe")
        self.state, self.failures, self.probing = Circuit.CLOSED, 0, False

    def failure(self) -> None:
        self.failures += 1
        self.probing = False
        if self.state is Circuit.HALF_OPEN or self.failures >= self.threshold:
            if self.state is not Circuit.OPEN:
                self.opens += 1
            self.state, self.opened_at = Circuit.OPEN, self.clock()

    def release(self) -> None:
        """An attempt ended without saying anything about the provider (the caller went
        away): free the probe slot and leave the state as it was."""
        self.probing = False

    def retry_after(self) -> float:
        return max(0.0, self.open_s - (self.clock() - self.opened_at))


@dataclass(frozen=True)
class RetryPolicy:
    attempts_per_target: int = 2
    max_attempts: int = 4
    backoff_ms: int = 100  # doubled after each retry on the same target, capped at 2 s
    breaker_threshold: int = 5
    breaker_open_s: float = 30.0


def attempt_outcome(error: ProviderError | None) -> str:
    """Name an attempt's result for metrics and traces."""
    if error is None:
        return "ok"
    if error.code == "timeout":
        return "timeout"
    if error.code == "provider_unreachable":
        return "unreachable"
    if error.status == 429:
        return "rate_limited"
    if 400 <= error.status < 500 or not error.retryable:
        return "rejected"
    return "server_error"


@dataclass(frozen=True)
class Outcome[T]:
    value: T
    target: Target
    attempts: int


@dataclass
class Router:
    registry: Registry
    aliases: dict[str, list[str]] = field(default_factory=dict)
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    breakers: dict[str, Breaker] = field(default_factory=dict)
    # Each attempt is a client span, so a trace shows every retry and failover.
    tracer: Tracer = field(default_factory=NoOpTracer)
    # Called with each attempt's provider and outcome (see attempt_outcome), for metrics.
    on_attempt: Callable[[str, str], None] | None = None

    def __post_init__(self) -> None:
        self.routes: dict[str, Route] = {}
        providers = {p.name: p for p in self.registry.providers}
        for name, labels in self.aliases.items():
            if self.registry.get(name) is not None:
                raise ValueError(f"alias {name!r} has the same name as a served model")
            if not labels:
                raise ValueError(f"alias {name!r} has no targets")
            targets = []
            for label in labels:
                provider_name, slash, model = label.partition("/")
                provider = providers.get(provider_name)
                if not slash or not model:
                    raise ValueError(f'alias {name!r}: {label!r} is not "provider/model"')
                if provider is None:
                    raise ValueError(
                        f"alias {name!r}: provider {provider_name!r} is not configured "
                        f"(configured: {sorted(providers)})"
                    )
                if model not in provider.models():
                    raise ValueError(
                        f"alias {name!r}: {provider_name} does not serve {model!r} "
                        f"(it serves {provider.models()})"
                    )
                targets.append(Target(provider, model))
            self.routes[name] = Route(name, tuple(targets), alias=True)
        for provider in self.registry.providers:
            self.breaker(provider.name)

    def breaker(self, provider: str) -> Breaker:
        if provider not in self.breakers:
            self.breakers[provider] = Breaker(
                self.policy.breaker_threshold, self.policy.breaker_open_s, self.clock
            )
        return self.breakers[provider]

    def resolve(self, name: str) -> Route:
        if name in self.routes:
            return self.routes[name]
        provider = self.registry.get(name)
        if provider is None:
            raise GatewayError(
                404,
                f"The model {name!r} does not exist or is not served by this gateway.",
                code="model_not_found",
                param="model",
            )
        return Route(name, (Target(provider, name),))

    def circuits(self) -> dict[str, str]:
        for breaker in self.breakers.values():
            # Report an open circuit whose wait is over as half-open, without claiming a probe.
            if breaker.state is Circuit.OPEN and breaker.retry_after() == 0:
                breaker.state = Circuit.HALF_OPEN
        return {name: str(b.state) for name, b in sorted(self.breakers.items())}

    def opens(self) -> dict[str, int]:
        return {name: b.opens for name, b in sorted(self.breakers.items())}

    def failed(self, target: Target) -> None:
        """A stream broke after it started: count it against the provider, retry nothing."""
        self.breaker(target.provider.name).failure()
        self._report(target, "broken_stream")

    def _report(self, target: Target, outcome: str) -> None:
        if self.on_attempt is not None:
            self.on_attempt(target.provider.name, outcome)

    def _backoff(self, retry: int) -> float:
        base = min(self.policy.backoff_ms * 2**retry, 2000) / 1000
        return base * random.uniform(0.5, 1.0)

    async def run[T](
        self,
        route: Route,
        attempt: Callable[[Target], Awaitable[T]],
        *,
        timeout_s: float | None = None,
    ) -> Outcome[T]:
        """Try the route's targets in order until one answers. `attempt` must raise
        ProviderError for a failure, and clean up after itself if it is cancelled."""
        attempts = 0
        last: ProviderError | None = None
        skipped: list[str] = []
        for target in route.targets:
            breaker = self.breaker(target.provider.name)
            for retry in range(self.policy.attempts_per_target):
                if attempts >= self.policy.max_attempts:
                    break
                if not breaker.allow():
                    skipped.append(target.provider.name)
                    break
                attempts += 1
                with self.tracer.start_as_current_span(
                    f"chat {target.model}",
                    kind=SpanKind.CLIENT,
                    attributes={
                        "gen_ai.operation.name": "chat",
                        "gen_ai.provider.name": target.provider.name,
                        "gen_ai.request.model": target.model,
                        "switchyard.route": route.name,
                        "switchyard.attempt": attempts,
                    },
                    record_exception=False,
                    set_status_on_exception=False,
                ) as span:
                    try:
                        async with asyncio.timeout(timeout_s):
                            value = await attempt(target)
                    except TimeoutError:
                        error = ProviderError(
                            f"no answer within {timeout_s:g} s",
                            provider=target.provider.name,
                            status=504,
                            code="timeout",
                        )
                    except ProviderError as exc:
                        error = exc
                    except BaseException:
                        breaker.release()
                        span.set_attribute("error.type", "cancelled")
                        raise
                    else:
                        breaker.success()
                        self._report(target, "ok")
                        return Outcome(value, target, attempts)
                    outcome = attempt_outcome(error)
                    span.set_attribute("error.type", error.code)
                    span.set_attribute("switchyard.outcome", outcome)
                    span.set_status(Status(StatusCode.ERROR, str(error)))
                self._report(target, outcome)

                if not error.retryable:
                    # The provider answered; the request is what it refused. Other providers
                    # would refuse it too, and the provider is healthy.
                    breaker.success()
                    raise error
                breaker.failure()
                last = error
                log.warning(
                    "attempt %d for %s on %s failed: %s %s",
                    attempts,
                    route.name,
                    target.label,
                    error.code,
                    error,
                )
                if error.status == 429:
                    break  # this provider is throttling us; ask the next one
                last_try = retry + 1 >= self.policy.attempts_per_target
                if not last_try and attempts < self.policy.max_attempts:
                    if breaker.state is Circuit.OPEN:
                        break  # that failure opened the circuit; move on
                    await self.sleep(self._backoff(retry))
            if attempts >= self.policy.max_attempts:
                break
        if last is not None:
            raise last
        wait = min(self.breaker(p).retry_after() for p in skipped) if skipped else 0.0
        raise GatewayError(
            503,
            f"No provider for {route.name!r} is available right now: the circuit is open for "
            f"{', '.join(sorted(set(skipped)))}.",
            type="api_error",
            code="no_healthy_provider",
            headers={"retry-after": str(max(1, math.ceil(wait)))},
        )
