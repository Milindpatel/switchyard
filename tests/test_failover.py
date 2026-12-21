"""Failover through the HTTP surface, one injected fault at a time: what is retried, where,
how often, and what is never retried."""

import json
import time
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path

import fakeredis
import httpx
import openai
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from switchyard.app import create_app
from switchyard.budgets import BudgetGuard
from switchyard.config import Settings
from switchyard.db import UsageEvent
from switchyard.keys import KeyStore
from switchyard.limits import RateLimiter
from switchyard.pricing import Price, PriceTable
from switchyard.providers import AnthropicProvider, FakeProvider
from switchyard.registry import Registry
from switchyard.routing import RetryPolicy, Router
from tests.mock_upstream import Upstream, anthropic_message, anthropic_stream

ROUTES = {"fast": ["primary/p-small", "backup/b-small"]}


def ask(model: str = "fast", **extra: object) -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": "hello"}], **extra}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Gateway:
    """A gateway with a primary and a backup offline provider, a fake clock and no real sleep."""

    def __init__(self, *, settings: Settings | None = None, **policy: float) -> None:
        self.primary = FakeProvider(["p-small"], name="primary", hang_s=5)
        self.backup = FakeProvider(["b-small"], name="backup", hang_s=5)
        self.clock = Clock()
        self.waits: list[float] = []

        async def sleep(seconds: float) -> None:
            self.waits.append(seconds)

        self.router = Router(
            Registry([self.primary, self.backup]),
            ROUTES,
            RetryPolicy(**policy),  # type: ignore[arg-type]
            clock=self.clock,
            sleep=sleep,
        )
        app = create_app(
            settings or Settings(require_keys=False, redis_url=None),
            limiter=RateLimiter(None),
            router=self.router,
        )
        self.client = TestClient(app)


@pytest.fixture
def gw() -> Iterator[Gateway]:
    gateway = Gateway()
    with gateway.client:
        yield gateway


def served(r: httpx.Response) -> tuple[str, str, str]:
    return (
        r.headers["x-switchyard-provider"],
        r.headers["x-switchyard-model"],
        r.headers["x-switchyard-attempts"],
    )


def stream_text(body: str) -> str:
    out = []
    for line in body.splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[6:]).get("choices", []):
                out.append(choice["delta"].get("content") or "")
    return "".join(out)


def test_a_healthy_primary_answers_first(gw: Gateway) -> None:
    r = gw.client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 200
    assert served(r) == ("primary", "p-small", "1")
    assert r.json()["model"] == "p-small"
    assert gw.backup.calls == 0


def test_a_5xx_is_retried_once_on_the_same_provider(gw: Gateway) -> None:
    gw.primary.faults.extend(["500"])
    r = gw.client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 200
    assert served(r) == ("primary", "p-small", "2")
    assert len(gw.waits) == 1  # a short backoff between the two tries


def test_two_5xx_fail_over_to_the_next_target(gw: Gateway) -> None:
    gw.primary.faults.extend(["503", "500"])
    r = gw.client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 200
    assert served(r) == ("backup", "b-small", "3")
    assert "Offline answer from b-small" in r.json()["choices"][0]["message"]["content"]


def test_a_429_moves_on_at_once(gw: Gateway) -> None:
    gw.primary.faults.extend(["429"])
    r = gw.client.post("/v1/chat/completions", json=ask())
    assert served(r) == ("backup", "b-small", "2")
    assert gw.primary.calls == 1 and gw.waits == []  # no second try at a throttling provider


def test_a_bad_request_is_not_retried_anywhere(gw: Gateway) -> None:
    gw.primary.faults.extend(["400"])
    r = gw.client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "provider_rejected"
    assert gw.primary.calls == 1 and gw.backup.calls == 0
    assert gw.router.circuits()["primary"] == "closed"  # it answered: it is healthy


def test_a_hung_provider_times_out_and_fails_over() -> None:
    gw = Gateway(
        settings=Settings(require_keys=False, redis_url=None, request_timeout_s=0.2),
        attempts_per_target=1,
    )
    gw.primary.faults.extend(["timeout"])
    with gw.client:
        start = time.monotonic()
        r = gw.client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 200
    assert served(r) == ("backup", "b-small", "2")
    assert time.monotonic() - start < 2  # the 5 s hang was cut off at 0.2 s


def test_when_every_target_fails_the_caller_gets_the_last_error(gw: Gateway) -> None:
    gw.primary.faults.extend(["503", "503"])
    gw.backup.faults.extend(["503", "503"])
    r = gw.client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "provider_unavailable"
    assert "backup" in r.json()["error"]["message"]
    assert gw.primary.calls + gw.backup.calls == 4


def test_a_stream_fails_over_before_its_first_byte(gw: Gateway) -> None:
    gw.primary.faults.extend(["503", "503"])
    with gw.client.stream("POST", "/v1/chat/completions", json=ask(stream=True)) as r:
        body = r.read().decode()
    assert r.status_code == 200 and served(r) == ("backup", "b-small", "3")
    assert stream_text(body) == "Offline answer from b-small. You asked: hello"
    assert '"model":"b-small"' in body and "data: [DONE]" in body


def test_a_stream_that_never_starts_times_out_and_fails_over() -> None:
    gw = Gateway(
        settings=Settings(require_keys=False, redis_url=None, first_byte_timeout_s=0.2),
        attempts_per_target=1,
    )
    gw.primary.faults.extend(["timeout"])
    with gw.client, gw.client.stream("POST", "/v1/chat/completions", json=ask(stream=True)) as r:
        body = r.read().decode()
    assert served(r) == ("backup", "b-small", "2")
    assert stream_text(body).startswith("Offline answer from b-small")


def test_a_stream_that_breaks_after_it_started_is_never_retried(gw: Gateway) -> None:
    gw.primary.faults.extend(["midstream"])
    with gw.client.stream("POST", "/v1/chat/completions", json=ask(stream=True)) as r:
        body = r.read().decode()
    assert r.status_code == 200 and served(r) == ("primary", "p-small", "1")
    assert stream_text(body) == "Offline"  # half an answer, then the error, then nothing
    assert '"code":"provider_unavailable"' in body and "[DONE]" not in body
    assert gw.backup.calls == 0
    assert gw.router.breakers["primary"].failures == 1  # still counted against the provider


def test_the_sdk_raises_a_mid_stream_failure(gw: Gateway) -> None:
    gw.primary.faults.extend(["midstream"])
    client = openai.OpenAI(base_url="http://testserver/v1", api_key="x", http_client=gw.client)
    with pytest.raises(openai.APIError, match="mid-stream"):
        for _ in client.chat.completions.create(
            model="fast", messages=[{"role": "user", "content": "hello"}], stream=True
        ):
            pass


def test_an_open_circuit_skips_the_provider_until_a_probe_succeeds() -> None:
    gw = Gateway(attempts_per_target=1, breaker_threshold=2, breaker_open_s=30)
    gw.primary.faults.extend(["500", "500"])
    with gw.client:
        for _ in range(2):
            assert served(gw.client.post("/v1/chat/completions", json=ask()))[0] == "backup"
        assert gw.client.get("/healthz").json()["circuits"] == {
            "backup": "closed",
            "primary": "open",
        }
        # Open: primary isn't even tried.
        r = gw.client.post("/v1/chat/completions", json=ask())
        assert served(r) == ("backup", "b-small", "1") and gw.primary.calls == 2

        gw.clock.now += 30
        assert gw.client.get("/healthz").json()["circuits"]["primary"] == "half_open"
        r = gw.client.post("/v1/chat/completions", json=ask())  # the probe, and it works
        assert served(r) == ("primary", "p-small", "1")
        assert gw.client.get("/healthz").json()["circuits"]["primary"] == "closed"


def test_with_every_circuit_open_the_gateway_says_when_to_come_back() -> None:
    gw = Gateway(attempts_per_target=1, breaker_threshold=1, breaker_open_s=30)
    gw.primary.faults.extend(["500"])
    gw.backup.faults.extend(["500"])
    with gw.client:
        assert gw.client.post("/v1/chat/completions", json=ask()).status_code == 502
        gw.clock.now += 10
        r = gw.client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "no_healthy_provider"
    assert r.headers["retry-after"] == "20"
    assert gw.primary.calls == 1 and gw.backup.calls == 1


def test_aliases_are_listed_and_can_be_granted_on_their_own(store: KeyStore) -> None:
    primary = FakeProvider(["p-small"], name="primary")
    backup = FakeProvider(["b-small"], name="backup")
    router = Router(Registry([primary, backup]), ROUTES)
    app = create_app(Settings(redis_url=None), keys=store, limiter=RateLimiter(None), router=router)
    store.create_team("search", models=["fast"])
    raw, _ = store.create_key("search")
    headers = {"authorization": f"Bearer {raw}"}
    with TestClient(app) as client:
        models = [m["id"] for m in client.get("/v1/models", headers=headers).json()["data"]]
        assert models == ["fast"]
        # The alias is the grant: the team gets its fallbacks without being granted each model.
        primary.faults.extend(["503", "503"])
        r = client.post("/v1/chat/completions", json=ask(), headers=headers)
        assert served(r)[0] == "backup"
        r = client.post("/v1/chat/completions", json=ask("b-small"), headers=headers)
        assert r.status_code == 403


def test_the_routes_file_is_read_at_start_up(tmp_path: Path) -> None:
    path = tmp_path / "routes.toml"
    path.write_text('[aliases]\nquick = ["fake/fake-small"]\n')
    settings = Settings(require_keys=False, redis_url=None, routes_file=str(path))
    with TestClient(create_app(settings, limiter=RateLimiter(None))) as client:
        assert client.post("/v1/chat/completions", json=ask("quick")).json()["model"] == (
            "fake-small"
        )
        assert client.get("/healthz").json()["aliases"] == ["quick"]
    path.write_text('[aliases]\nquick = ["fake/gpt-9"]\n')
    with pytest.raises(ValueError, match="does not serve 'gpt-9'"):
        create_app(settings, limiter=RateLimiter(None))


# Budgets and the usage record follow the model that answered.

PRICES = PriceTable(
    {"p-small": Price(Decimal(1), Decimal(4000)), "b-small": Price(Decimal(1), Decimal(1000))}
)


@pytest.fixture
async def priced(store: KeyStore) -> AsyncIterator[tuple[Gateway, httpx.AsyncClient]]:
    redis = fakeredis.FakeAsyncRedis()
    gw = Gateway()
    app = create_app(
        Settings(redis_url=None),
        keys=store,
        limiter=RateLimiter(redis),
        budgets=BudgetGuard(redis, store, PRICES),
        router=gw.router,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield gw, client
    await redis.aclose()


def budget_key(store: KeyStore, daily: str) -> dict[str, str]:
    store.create_team("search")
    store.set_team_budget("search", daily=Decimal(daily), monthly=None, alert_percent=None)
    raw, _ = store.create_key("search")
    return {"authorization": f"Bearer {raw}"}


@pytest.mark.anyio
async def test_a_failed_over_call_is_charged_at_the_backups_price(
    priced: tuple[Gateway, httpx.AsyncClient], store: KeyStore
) -> None:
    gw, client = priced
    headers = budget_key(store, "1.00")
    gw.primary.faults.extend(["503", "503"])
    r = await client.post("/v1/chat/completions", json=ask(max_tokens=20), headers=headers)
    assert served(r)[0] == "backup"
    usage = r.json()["usage"]
    with Session(store.engine) as session:
        events = list(session.scalars(select(UsageEvent)))
    assert [(e.provider, e.model) for e in events] == [("backup", "b-small")]
    expected = (Decimal(usage["prompt_tokens"]) + Decimal(usage["completion_tokens"]) * 1000) / (
        1_000_000
    )
    assert events[0].cost_usd == expected


@pytest.mark.anyio
async def test_an_alias_reserves_at_its_dearest_target(
    priced: tuple[Gateway, httpx.AsyncClient], store: KeyStore
) -> None:
    gw, client = priced
    # 20 output tokens reserve $0.02 at b-small's price but $0.08 at p-small's. A $0.05 cap
    # lets b-small through on its own, but not the alias, which might land on p-small.
    headers = budget_key(store, "0.05")
    r = await client.post(
        "/v1/chat/completions", json=ask("b-small", max_tokens=20), headers=headers
    )
    assert r.status_code == 200
    r = await client.post("/v1/chat/completions", json=ask(max_tokens=20), headers=headers)
    assert r.status_code == 402
    assert gw.primary.calls == 0


# The Anthropic pass-through fails over between Anthropic targets only.


def claude(name: str, model: str, upstream: Upstream) -> AnthropicProvider:
    return AnthropicProvider(
        name=name,
        api_key=f"sk-ant-{name}",
        models=[model],
        base_url=f"https://{name}.anthropic.test",
        transport=upstream.transport(),
    )


def overloaded() -> httpx.Response:
    return httpx.Response(
        529, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
    )


def messages_gateway(first: Upstream, second: Upstream) -> TestClient:
    providers = [claude("main", "claude-a", first), claude("spare", "claude-b", second)]
    router = Router(
        Registry([*providers, FakeProvider()]),  # type: ignore[list-item]
        {"smart": ["main/claude-a", "spare/claude-b", "fake/fake-small"]},
        RetryPolicy(attempts_per_target=1),
    )
    settings = Settings(require_keys=False, redis_url=None)
    return TestClient(create_app(settings, limiter=RateLimiter(None), router=router))


BODY = {"model": "smart", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}


def test_messages_fail_over_with_only_the_model_rewritten() -> None:
    first = Upstream(lambda _: overloaded())
    second = Upstream(lambda _: httpx.Response(200, json=anthropic_message("from b")))
    with messages_gateway(first, second) as client:
        r = client.post("/v1/messages", json=BODY, headers={"anthropic-beta": "x"})
    assert r.status_code == 200 and served(r) == ("spare", "claude-b", "2")
    assert first.last_json["model"] == "claude-a"
    assert second.last_json == {**BODY, "model": "claude-b"}
    assert second.requests[-1].headers["x-api-key"] == "sk-ant-spare"
    assert second.requests[-1].headers["anthropic-beta"] == "x"


def test_messages_return_anthropics_own_error_when_every_target_refuses() -> None:
    first = Upstream(lambda _: overloaded())
    second = Upstream(lambda _: overloaded())
    with messages_gateway(first, second) as client:
        r = client.post("/v1/messages", json=BODY)
    assert r.status_code == 529
    assert r.json()["error"]["type"] == "overloaded_error"
    assert len(first.requests) == len(second.requests) == 1  # fake-small is never tried


def test_messages_pass_a_bad_request_straight_back() -> None:
    bad = httpx.Response(
        400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}
    )
    first = Upstream(lambda _: bad)
    second = Upstream(lambda _: httpx.Response(200, json=anthropic_message()))
    with messages_gateway(first, second) as client:
        r = client.post("/v1/messages", json=BODY)
    assert r.status_code == 400 and r.json()["error"]["message"] == "no"
    assert second.requests == []


def test_a_message_stream_fails_over_before_it_starts() -> None:
    first = Upstream(lambda _: overloaded())
    second = Upstream(
        lambda _: httpx.Response(
            200,
            content=anthropic_stream(["Hel", "lo"]),
            headers={"content-type": "text/event-stream"},
        )
    )
    with (
        messages_gateway(first, second) as client,
        client.stream("POST", "/v1/messages", json={**BODY, "stream": True}) as r,
    ):
        body = r.read().decode()
    assert r.status_code == 200 and served(r) == ("spare", "claude-b", "2")
    assert "message_stop" in body
