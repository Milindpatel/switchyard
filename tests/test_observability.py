"""Metrics, traces, the generated dashboard and the alert rules: each checked against what the
gateway really exports."""

import json
import re
import subprocess
import sys
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client.parser import text_string_to_metric_families
from redis.asyncio import Redis

from switchyard.app import create_app
from switchyard.budgets import BudgetGuard
from switchyard.config import Settings
from switchyard.keys import KeyStore
from switchyard.limits import RateLimiter
from switchyard.metrics import LabelCap, Metrics
from switchyard.pricing import Price, PriceTable
from switchyard.providers import AnthropicProvider, FakeProvider
from switchyard.registry import Registry
from switchyard.routing import RetryPolicy, Router
from tests.mock_upstream import Upstream, anthropic_message

ROOT = Path(__file__).resolve().parent.parent
TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
PARENT = f"00-{TRACE_ID}-b7ad6b7169203331-01"


def ask(model: str = "fast", **extra: object) -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": "hello"}], **extra}


class Observed:
    def __init__(self, store: KeyStore | None = None, redis: Redis | None = None) -> None:
        self.primary = FakeProvider(["p-small"], name="primary")
        self.backup = FakeProvider(["b-small"], name="backup")

        async def no_sleep(_: float) -> None:
            return None

        router = Router(
            Registry([self.primary, self.backup]),
            {"fast": ["primary/p-small", "backup/b-small"]},
            RetryPolicy(),
            sleep=no_sleep,
        )
        self.spans = InMemorySpanExporter()
        traces = TracerProvider()
        traces.add_span_processor(SimpleSpanProcessor(self.spans))
        prices = PriceTable(
            {"p-small": Price(Decimal(1), Decimal(2)), "b-small": Price(Decimal(1), Decimal(2))}
        )
        self.app = create_app(
            Settings(require_keys=store is not None, redis_url=None),
            keys=store,
            limiter=RateLimiter(redis),
            budgets=BudgetGuard(redis, store, prices),
            router=router,
            traces=traces,
        )
        self.client = TestClient(self.app)

    def metrics(self) -> dict[str, list[tuple[dict[str, str], float]]]:
        text = self.client.get("/metrics").text
        out: dict[str, list[tuple[dict[str, str], float]]] = {}
        for family in text_string_to_metric_families(text):
            for sample in family.samples:
                out.setdefault(sample.name, []).append((sample.labels, sample.value))
        return out

    def value(self, name: str, **labels: str) -> float:
        return sum(
            v
            for got, v in self.metrics().get(name, [])
            if all(got.get(k) == want for k, want in labels.items())
        )

    def finished(self) -> list[ReadableSpan]:
        return list(self.spans.get_finished_spans())


@pytest.fixture
def obs() -> Iterator[Observed]:
    observed = Observed()
    with observed.client:
        yield observed


def test_a_call_is_counted_timed_and_priced(obs: Observed) -> None:
    r = obs.client.post("/v1/chat/completions", json=ask(max_tokens=20))
    assert r.status_code == 200
    usage = r.json()["usage"]
    assert obs.value("switchyard_requests_total", route="fast", status="200", code="none") == 1
    assert (
        obs.value("switchyard_request_duration_seconds_count", route="fast", provider="primary")
        == 1
    )
    assert obs.value("switchyard_provider_attempts_total", provider="primary", outcome="ok") == 1
    assert (
        obs.value("switchyard_tokens_total", model="p-small", kind="input")
        == usage["prompt_tokens"]
    )
    assert (
        obs.value("switchyard_tokens_total", model="p-small", kind="output")
        == usage["completion_tokens"]
    )
    # Keys are off here, so there is no team; with keys on the label is the team's name.
    assert obs.value("switchyard_tokens_total", team="none") > 0
    assert obs.value("switchyard_request_attempts_bucket", route="fast", le="1.0") == 1
    assert obs.value("switchyard_requests_in_flight") == 0


def test_failover_shows_in_attempts_and_circuits(obs: Observed) -> None:
    obs.primary.faults.extend(["503", "timeout"])
    obs.primary.hang_s = 0  # the injected hang raises at once: a timeout without the wait
    r = obs.client.post("/v1/chat/completions", json=ask())
    assert r.headers["x-switchyard-attempts"] == "3"
    assert (
        obs.value("switchyard_provider_attempts_total", provider="primary", outcome="server_error")
        == 1
    )
    assert (
        obs.value("switchyard_provider_attempts_total", provider="primary", outcome="timeout") == 1
    )
    assert obs.value("switchyard_provider_attempts_total", provider="backup", outcome="ok") == 1
    assert obs.value("switchyard_request_attempts_bucket", route="fast", le="1.0") == 0
    assert obs.value("switchyard_request_attempts_bucket", route="fast", le="3.0") == 1
    assert obs.value("switchyard_circuit_state", provider="primary") == 0
    assert obs.value("switchyard_circuit_opens_total", provider="primary") == 0


def test_an_open_circuit_is_exported() -> None:
    obs = Observed()
    obs.primary.faults.extend(["500"] * 10)
    with obs.client:
        for _ in range(3):
            obs.client.post("/v1/chat/completions", json=ask())
        assert obs.value("switchyard_circuit_state", provider="primary") == 2
        assert obs.value("switchyard_circuit_opens_total", provider="primary") == 1


def test_errors_are_counted_by_code(obs: Observed) -> None:
    obs.client.post("/v1/chat/completions", json=ask("nope"))
    obs.primary.faults.extend(["400"])
    obs.client.post("/v1/chat/completions", json=ask())
    assert obs.value("switchyard_requests_total", status="404", code="model_not_found") == 1
    assert (
        obs.value("switchyard_requests_total", route="fast", status="400", code="provider_rejected")
        == 1
    )
    assert (
        obs.value("switchyard_provider_attempts_total", provider="primary", outcome="rejected") == 1
    )


def test_streams_record_time_to_first_token_and_breaks(obs: Observed) -> None:
    with obs.client.stream("POST", "/v1/chat/completions", json=ask(stream=True)) as r:
        r.read()
    assert (
        obs.value("switchyard_time_to_first_token_seconds_count", route="fast", provider="primary")
        == 1
    )
    obs.primary.faults.extend(["midstream"])
    with obs.client.stream("POST", "/v1/chat/completions", json=ask(stream=True)) as r:
        r.read()
    assert obs.value("switchyard_requests_total", status="200", code="broken_stream") == 1
    assert (
        obs.value("switchyard_provider_attempts_total", provider="primary", outcome="broken_stream")
        == 1
    )


def test_the_server_span_joins_the_callers_trace(obs: Observed) -> None:
    obs.primary.faults.extend(["503", "503"])
    r = obs.client.post("/v1/chat/completions", json=ask(), headers={"traceparent": PARENT})
    assert r.status_code == 200
    spans = obs.finished()
    server = next(s for s in spans if s.kind is SpanKind.SERVER)
    attempts = sorted(
        (s for s in spans if s.kind is SpanKind.CLIENT), key=lambda s: s.start_time or 0
    )
    assert format(server.context.trace_id, "032x") == TRACE_ID
    assert server.parent is not None and format(server.parent.span_id, "016x") == "b7ad6b7169203331"
    assert server.name == "POST /v1/chat/completions"
    attrs = dict(server.attributes or {})
    assert attrs["switchyard.route"] == "fast" and attrs["switchyard.alias"] is True
    assert attrs["gen_ai.provider.name"] == "backup"
    assert attrs["gen_ai.response.model"] == "b-small"
    assert attrs["switchyard.attempts"] == 3
    assert attrs["gen_ai.usage.output_tokens"] == r.json()["usage"]["completion_tokens"]
    assert attrs["http.response.status_code"] == 200

    # One client span per attempt, children of the server span, the failures marked.
    assert [s.name for s in attempts] == ["chat p-small", "chat p-small", "chat b-small"]
    assert all(
        s.parent is not None and s.parent.span_id == server.context.span_id for s in attempts
    )
    assert [s.status.status_code for s in attempts] == [
        StatusCode.ERROR,
        StatusCode.ERROR,
        StatusCode.UNSET,
    ]
    assert dict(attempts[0].attributes or {})["error.type"] == "provider_unavailable"
    assert [dict(s.attributes or {})["switchyard.attempt"] for s in attempts] == [1, 2, 3]


def test_a_failed_request_marks_its_span(obs: Observed) -> None:
    obs.client.post("/v1/chat/completions", json=ask("nope"))
    (server,) = obs.finished()
    assert server.status.status_code is StatusCode.ERROR
    assert dict(server.attributes or {})["error.type"] == "model_not_found"


def test_the_pass_through_sends_anthropic_the_attempts_context() -> None:
    upstream = Upstream(lambda _: httpx.Response(200, json=anthropic_message()))
    claude = AnthropicProvider(
        api_key="sk-ant",
        models=["claude-test"],
        base_url="https://api.anthropic.test",
        transport=upstream.transport(),
    )
    spans = InMemorySpanExporter()
    traces = TracerProvider()
    traces.add_span_processor(SimpleSpanProcessor(spans))
    app = create_app(
        Settings(require_keys=False, redis_url=None),
        providers=[claude],
        limiter=RateLimiter(None),
        traces=traces,
    )
    body = {
        "model": "claude-test",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": "hi"}],
    }
    with TestClient(app) as client:
        assert (
            client.post("/v1/messages", json=body, headers={"traceparent": PARENT}).status_code
            == 200
        )
    sent = upstream.requests[-1].headers["traceparent"]
    attempt = next(s for s in spans.get_finished_spans() if s.kind is SpanKind.CLIENT)
    assert sent == f"00-{TRACE_ID}-{attempt.context.span_id:016x}-01"


@pytest.mark.anyio
async def test_budgets_and_redis_outages_are_exported(store: KeyStore) -> None:
    redis = fakeredis.FakeAsyncRedis()
    obs = Observed(store, redis)
    store.create_team("search")
    store.set_team_budget("search", daily=Decimal("0.01"), monthly=None, alert_percent=None)
    raw, _ = store.create_key("search")
    headers = {"authorization": f"Bearer {raw}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=obs.app), base_url="http://t"
    ) as c:
        assert (
            await c.post("/v1/chat/completions", json=ask(max_tokens=20), headers=headers)
        ).status_code == 200
        text = (await c.get("/metrics")).text
    used = [
        s
        for f in text_string_to_metric_families(text)
        for s in f.samples
        if s.name == "switchyard_budget_used_ratio"
    ]
    assert used[0].labels == {"team": "search", "period": "daily"}
    assert 0 < used[0].value <= 1
    await redis.aclose()

    down = Observed(store, Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2))
    store.set_team_limits("search", rpm=10, tpm=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=down.app), base_url="http://t"
    ) as c:
        await c.post("/v1/chat/completions", json=ask(max_tokens=20), headers=headers)
        text = (await c.get("/metrics")).text
    outages = {
        s.labels["component"]: s.value
        for f in text_string_to_metric_families(text)
        for s in f.samples
        if s.name == "switchyard_limiter_unavailable_total"
    }
    assert outages == {"rate limits": 1, "budgets": 1}


def test_team_labels_are_capped() -> None:
    cap = LabelCap(2)
    assert [cap(t) for t in ["a", "b", "c", "a", None]] == ["a", "b", "other", "a", "none"]


# The dashboard and the alert rules only query metrics the gateway exports.


def exported_names() -> set[str]:
    metrics = Metrics()
    metrics.watch_circuits(lambda: {"p": "closed"}, lambda: {"p": 0})
    names = set()
    for family in metrics.registry.collect():
        names.add(family.name)
        names.update(s.name for s in family.samples)
    # Counters and histograms are exported with these suffixes before any sample exists.
    for name in list(names):
        names.update({f"{name}_total", f"{name}_bucket", f"{name}_count", f"{name}_sum"})
    return names


def queried_names(text: str) -> set[str]:
    return set(re.findall(r"\bswitchyard_[a-z_]+\b", text))


def test_every_dashboard_query_uses_an_exported_metric() -> None:
    dashboard = json.loads((ROOT / "deploy/grafana/dashboards/switchyard.json").read_text())
    exprs = " ".join(t["expr"] for p in dashboard["panels"] for t in p.get("targets", []))
    used = queried_names(exprs)
    assert used and used <= exported_names(), used - exported_names()


def test_every_alert_rule_uses_an_exported_metric() -> None:
    rules = (ROOT / "deploy/prometheus/alerts.yml").read_text()
    used = {n for n in queried_names(rules)}
    assert used and used <= exported_names(), used - exported_names()


def test_every_alert_has_a_runbook() -> None:
    rules = (ROOT / "deploy/prometheus/alerts.yml").read_text()
    for name in re.findall(r"runbook_url: \S+/docs/runbooks/(\S+)", rules):
        assert (ROOT / "docs/runbooks" / name).exists(), name


def test_the_committed_dashboard_matches_the_script() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/build_dashboards.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
