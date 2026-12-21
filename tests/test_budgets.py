"""Budgets through the HTTP surface: caps, settling, the usage record, restarts, outages, bursts."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from redis.asyncio import Redis

from switchyard.app import create_app
from switchyard.budgets import BudgetGuard
from switchyard.config import Settings
from switchyard.keys import KeyStore
from switchyard.limits import RateLimiter
from switchyard.pricing import Price, PriceTable
from switchyard.providers import AnthropicProvider, FakeProvider
from tests.mock_upstream import Upstream, anthropic_message, anthropic_stream

pytestmark = pytest.mark.anyio

# $1 per million input tokens, $1,000 per million output tokens: output dominates, so the
# arithmetic below is easy to follow. For ASK, fake-small reads 4 prompt tokens and answers 12,
# so a call costs $0.012004 and reserves $0.020004 (its 20-token output cap).
PRICES = PriceTable(
    {
        "fake-small": Price(Decimal(1), Decimal(1000)),
        "claude-test": Price(
            Decimal(3), Decimal(15), cache_read=Decimal("0.3"), cache_write=Decimal("3.75")
        ),
    }
)
ASK = {"model": "fake-small", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 20}
COST = Decimal("0.012004")
RESERVE = Decimal("0.020004")
SINCE = datetime(2000, 1, 1, tzinfo=UTC)


def make(
    store: KeyStore, redis: Redis | None, providers: list[object] | None = None
) -> httpx.AsyncClient:
    app = create_app(
        Settings(),
        providers=providers or [FakeProvider()],  # type: ignore[arg-type]
        keys=store,
        limiter=RateLimiter(redis),
        budgets=BudgetGuard(redis, store, PRICES),
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
async def gateway(store: KeyStore, redis: Redis) -> AsyncIterator[httpx.AsyncClient]:
    async with make(store, redis) as client:
        yield client


def team(
    store: KeyStore, daily: str | None = None, monthly: str | None = None, alert: int | None = None
) -> dict[str, str]:
    store.create_team("search")
    store.set_team_budget(
        "search",
        daily=Decimal(daily) if daily else None,
        monthly=Decimal(monthly) if monthly else None,
        alert_percent=alert,
    )
    raw, _ = store.create_key("search")
    return {"authorization": f"Bearer {raw}"}


def spent(store: KeyStore) -> Decimal:
    return sum((r.cost for r in store.spend_report(SINCE)), Decimal(0))


async def test_the_numbers_this_file_relies_on(gateway: httpx.AsyncClient, store: KeyStore) -> None:
    headers = team(store)
    usage = (await gateway.post("/v1/chat/completions", json=ASK, headers=headers)).json()["usage"]
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (4, 12)
    assert spent(store) == COST


async def test_every_call_is_recorded_with_its_cost(
    gateway: httpx.AsyncClient, store: KeyStore
) -> None:
    headers = team(store)  # no budget: still recorded, for chargeback
    r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    usage = r.json()["usage"]
    expected = (
        Decimal(usage["prompt_tokens"]) * 1 + Decimal(usage["completion_tokens"]) * 1000
    ) / 1_000_000
    rows = store.spend_report(SINCE)
    assert [(r.team, r.model, r.calls) for r in rows] == [("search", "fake-small", 1)]
    assert rows[0].cost == expected
    assert "x-switchyard-budget-remaining-daily" not in r.headers


async def test_unpriced_models_are_recorded_without_a_cost(store: KeyStore, redis: Redis) -> None:
    headers = team(store)
    async with make(store, redis) as client:
        r = await client.post(
            "/v1/chat/completions", json={**ASK, "model": "fake-large"}, headers=headers
        )
    assert r.status_code == 200
    row = store.spend_report(SINCE)[0]
    assert row.unpriced_calls == 1 and row.cost == 0


async def test_a_budget_refuses_unpriced_models(
    gateway: httpx.AsyncClient, store: KeyStore
) -> None:
    headers = team(store, daily="5")
    r = await gateway.post(
        "/v1/chat/completions", json={**ASK, "model": "fake-large"}, headers=headers
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "model_not_priced"


async def test_daily_cap_with_reservation_then_settle(
    gateway: httpx.AsyncClient, store: KeyStore
) -> None:
    # Each call reserves 20 output tokens = $0.02 and costs about $0.018 once settled.
    headers = team(store, daily="0.05")
    codes = []
    for _ in range(5):
        r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
        codes.append(r.status_code)
    # After three calls $0.036 is spent, and a fourth reservation of $0.02 would pass $0.05.
    assert codes == [200, 200, 200, 402, 402]
    r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    body = r.json()["error"]
    assert body["code"] == "budget_exceeded" and body["type"] == "insufficient_quota"
    assert "daily budget of $0.05" in body["message"] and "UTC" in body["message"]
    assert spent(store) == 3 * COST


async def test_headers_show_what_is_left(gateway: httpx.AsyncClient, store: KeyStore) -> None:
    headers = team(store, daily="1", monthly="10")
    r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    # After reserving $0.02 (plus a few input tokens) and before settling.
    assert r.headers["x-switchyard-budget-remaining-daily"] == "0.98"
    assert r.headers["x-switchyard-budget-remaining-monthly"] == "9.98"


async def test_a_failed_call_costs_nothing(store: KeyStore, redis: Redis) -> None:
    headers = team(store, daily="0.03")
    async with make(store, redis, [FakeProvider(fail_every=1)]) as client:
        for _ in range(5):
            r = await client.post("/v1/chat/completions", json=ASK, headers=headers)
            assert r.status_code == 503  # the provider failed; the budget never got in the way
    async with make(store, redis) as client:
        assert (
            await client.post("/v1/chat/completions", json=ASK, headers=headers)
        ).status_code == 200


async def test_streams_are_settled(gateway: httpx.AsyncClient, store: KeyStore) -> None:
    headers = team(store, daily="1")
    r = await gateway.post("/v1/chat/completions", json={**ASK, "stream": True}, headers=headers)
    assert r.status_code == 200
    plain = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    rows = store.spend_report(SINCE)
    assert rows[0].calls == 2
    # The streamed and the plain answer are the same text, so they cost the same.
    usage = plain.json()["usage"]
    one = (Decimal(usage["prompt_tokens"]) + Decimal(usage["completion_tokens"]) * 1000) / 1_000_000
    assert rows[0].cost == 2 * one


async def test_pass_through_cost_uses_cache_prices(store: KeyStore, redis: Redis) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            return httpx.Response(
                200, content=anthropic_stream(["Hi"]), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=anthropic_message("hello"))

    claude = AnthropicProvider(
        api_key="k",
        models=["claude-test"],
        base_url="https://a.test",
        transport=Upstream(answer).transport(),
    )
    headers = team(store, monthly="10")
    raw = headers["authorization"].removeprefix("Bearer ")
    body = {
        "model": "claude-test",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with make(store, redis, [claude]) as client:
        r = await client.post("/v1/messages", json=body, headers={"x-api-key": raw})
        assert r.status_code == 200
        r = await client.post(
            "/v1/messages", json={**body, "stream": True}, headers={"x-api-key": raw}
        )
        assert "message_stop" in r.text
    rows = store.spend_report(SINCE)
    # Priced as the model that answered isn't listed, so by the one asked for:
    # plain: 20 fresh x $3 + 5 writes x $3.75 + 100 reads x $0.30 + 8 out x $15, per million
    plain = (
        20 * Decimal(3) + 5 * Decimal("3.75") + 100 * Decimal("0.3") + 8 * Decimal(15)
    ) / 1_000_000
    # streamed: 20 fresh + 100 reads, 1 output token ("Hi")
    streamed = (20 * Decimal(3) + 100 * Decimal("0.3") + 1 * Decimal(15)) / 1_000_000
    assert rows[0].model == "claude-test-5" and rows[0].calls == 2
    assert rows[0].cost == plain + streamed


async def test_counters_survive_a_redis_restart(
    gateway: httpx.AsyncClient, store: KeyStore, redis: Redis
) -> None:
    headers = team(store, daily="0.05")
    for _ in range(3):
        r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
        assert r.status_code == 200
    await redis.flushdb()  # Redis lost everything
    r = await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    # The counter was rebuilt from the usage record ($0.036), so the cap still holds.
    assert r.status_code == 402


async def test_without_redis_the_database_still_enforces_the_cap(store: KeyStore) -> None:
    headers = team(store, daily="0.01")
    down = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    async with make(store, down) as client:
        # Nothing spent yet: let through, and recorded.
        assert (
            await client.post("/v1/chat/completions", json=ASK, headers=headers)
        ).status_code == 200
        # $0.012 recorded is over $0.01: refused from the database alone.
        assert (
            await client.post("/v1/chat/completions", json=ASK, headers=headers)
        ).status_code == 402
    await down.aclose()


async def test_a_burst_cannot_spend_past_the_cap(
    gateway: httpx.AsyncClient, store: KeyStore
) -> None:
    # $0.50 a day; each call reserves about $0.02 and really costs about $0.018.
    headers = team(store, daily="0.50")
    responses = await asyncio.gather(
        *(gateway.post("/v1/chat/completions", json=ASK, headers=headers) for _ in range(200))
    )
    statuses = [r.status_code for r in responses]
    assert set(statuses) == {200, 402}
    # Reservations are taken atomically, so at least 24 fit before any settles, and settling
    # down to the real cost frees room for more, up to what $0.50 buys at the real cost.
    allowed = statuses.count(200)
    assert int(Decimal("0.50") / RESERVE) <= allowed <= int(Decimal("0.50") / COST)
    # The guarantee that matters: what was really spent never passes the cap.
    assert spent(store) == allowed * COST <= Decimal("0.50")


async def test_alert_is_logged_once(
    gateway: httpx.AsyncClient, store: KeyStore, caplog: pytest.LogCaptureFixture
) -> None:
    headers = team(store, daily="0.10", alert=50)
    for _ in range(8):  # crosses $0.05 on the fifth call
        await gateway.post("/v1/chat/completions", json=ASK, headers=headers)
    alerts = [r for r in caplog.records if "of its $0.10 daily budget" in r.getMessage()]
    assert len(alerts) == 1
