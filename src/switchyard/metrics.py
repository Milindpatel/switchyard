"""Prometheus metrics: what a dashboard and the alert rules in deploy/prometheus read.

Each app gets its own registry, served at /metrics, so tests and several apps in one process
never share counters. Team names become a label, capped at `max_teams` distinct values (the
rest count as "other") so a script that creates teams can't flood Prometheus.
"""

from collections.abc import Callable, Iterable
from decimal import Decimal
from threading import Lock

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from switchyard.tokens import TokenUsage

CIRCUIT_VALUES = {"closed": 0, "half_open": 1, "open": 2}

# Seconds. Model calls run from tens of milliseconds (offline, cached) to minutes.
LATENCY_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)


class LabelCap:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.seen: set[str] = set()
        self._lock = Lock()

    def __call__(self, value: str | None) -> str:
        if value is None:
            return "none"
        with self._lock:
            if value in self.seen:
                return value
            if len(self.seen) < self.limit:
                self.seen.add(value)
                return value
        return "other"


class CircuitCollector(Collector):
    """Reads the router's breakers at scrape time, so the gauge is never stale."""

    def __init__(self, circuits: Callable[[], dict[str, str]], opens: Callable[[], dict[str, int]]):
        self.circuits = circuits
        self.opens = opens

    def collect(self) -> Iterable[Metric]:
        state = GaugeMetricFamily(
            "switchyard_circuit_state",
            "Each provider's circuit: 0 closed, 1 half-open (probing), 2 open (skipped).",
            labels=["provider"],
        )
        for provider, value in self.circuits().items():
            state.add_metric([provider], CIRCUIT_VALUES[value])
        yield state
        opens = CounterMetricFamily(
            "switchyard_circuit_opens",
            "Times each provider's circuit has opened.",
            labels=["provider"],
        )
        for provider, count in self.opens().items():
            opens.add_metric([provider], count)
        yield opens


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None, max_teams: int = 200) -> None:
        self.registry = registry or CollectorRegistry()
        self.team = LabelCap(max_teams)
        r = self.registry
        self.requests = Counter(
            "switchyard_requests",
            "API requests answered, by what was asked for, team, status and error code.",
            ["route", "team", "status", "code"],
            registry=r,
        )
        self.duration = Histogram(
            "switchyard_request_duration_seconds",
            "Time from request to the last byte of the answer, streams included.",
            ["route", "provider"],
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.first_token = Histogram(
            "switchyard_time_to_first_token_seconds",
            "For streams: time from request to the provider's first event.",
            ["route", "provider"],
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.in_flight = Gauge(
            "switchyard_requests_in_flight", "API requests being answered.", registry=r
        )
        self.attempts = Counter(
            "switchyard_provider_attempts",
            "Calls to providers, by outcome: ok, rejected (the request's fault), rate_limited, "
            "timeout, server_error, unreachable, broken_stream.",
            ["provider", "outcome"],
            registry=r,
        )
        self.request_attempts = Histogram(
            "switchyard_request_attempts",
            "Provider attempts each answered request needed; above 1 means a retry or failover.",
            ["route"],
            buckets=(1, 2, 3, 4),
            registry=r,
        )
        self.tokens = Counter(
            "switchyard_tokens",
            "Tokens billed, by team, the model that answered, and kind.",
            ["team", "model", "kind"],
            registry=r,
        )
        self.cost = Counter(
            "switchyard_cost_usd",
            "US dollars spent, priced from the model that answered.",
            ["team", "model"],
            registry=r,
        )
        self.budget_used = Gauge(
            "switchyard_budget_used_ratio",
            "Share of each team's budget spent or reserved this period, as of its last call.",
            ["team", "period"],
            registry=r,
        )
        self.limiter_unavailable = Counter(
            "switchyard_limiter_unavailable",
            "Calls where Redis couldn't be reached, so a limit or budget wasn't enforced there.",
            ["component"],
            registry=r,
        )

    def watch_circuits(
        self, circuits: Callable[[], dict[str, str]], opens: Callable[[], dict[str, int]]
    ) -> None:
        self.registry.register(CircuitCollector(circuits, opens))

    def usage(self, team: str | None, model: str, usage: TokenUsage, cost: Decimal | None) -> None:
        label = self.team(team)
        for kind, count in (
            ("input", usage.fresh_input),
            ("output", usage.completion),
            ("cache_read", usage.cache_read),
            ("cache_write", usage.cache_write),
        ):
            if count > 0:
                self.tokens.labels(label, model, kind).inc(count)
        if cost:
            self.cost.labels(label, model).inc(float(cost))
