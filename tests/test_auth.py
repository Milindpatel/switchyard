"""Gateway keys on the HTTP surface, for both SDKs."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.auth import KeyCache
from switchyard.config import Settings
from switchyard.keys import KeyStore, hash_key
from switchyard.providers import AnthropicProvider, FakeProvider
from tests.conftest import ask
from tests.mock_upstream import Upstream, anthropic_message


@pytest.fixture
def setup(store: KeyStore) -> tuple[TestClient, KeyStore, Upstream]:
    upstream = Upstream(lambda _: httpx.Response(200, json=anthropic_message("hello")))
    claude = AnthropicProvider(
        api_key="sk-ant-gateway",
        models=["claude-test"],
        base_url="https://api.anthropic.test",
        transport=upstream.transport(),
    )
    app = create_app(Settings(), providers=[FakeProvider(), claude], keys=store)
    return TestClient(app), store, upstream


def bearer(key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


def test_missing_key_is_401(setup: tuple[TestClient, KeyStore, Upstream]) -> None:
    client, _, _ = setup
    r = client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "missing_api_key"
    assert client.get("/v1/models").status_code == 401


def test_health_needs_no_key(setup: tuple[TestClient, KeyStore, Upstream]) -> None:
    client, _, _ = setup
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["keys"] == "required"


@pytest.mark.parametrize("key", ["sy-wrong", "not-even-shaped-right"])
def test_bad_key_is_401(setup: tuple[TestClient, KeyStore, Upstream], key: str) -> None:
    client, store, _ = setup
    store.create_team("t")
    store.create_key("t")
    r = client.post("/v1/chat/completions", json=ask(), headers=bearer(key))
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"


def test_valid_key_by_either_header(setup: tuple[TestClient, KeyStore, Upstream]) -> None:
    client, store, _ = setup
    store.create_team("t")
    raw, _ = store.create_key("t")
    assert client.post("/v1/chat/completions", json=ask(), headers=bearer(raw)).status_code == 200
    r = client.post("/v1/chat/completions", json=ask(), headers={"x-api-key": raw})
    assert r.status_code == 200


def test_auth_comes_before_validation(setup: tuple[TestClient, KeyStore, Upstream]) -> None:
    client, _, _ = setup
    r = client.post("/v1/chat/completions", json={"model": "fake-small", "messages": []})
    assert r.status_code == 401


def test_revoked_key_stops_on_the_next_request_without_the_cache(store: KeyStore) -> None:
    client = TestClient(create_app(Settings(key_cache_s=0), keys=store))
    store.create_team("t")
    raw, record = store.create_key("t")
    assert client.post("/v1/chat/completions", json=ask(), headers=bearer(raw)).status_code == 200
    store.revoke(record.prefix)
    r = client.post("/v1/chat/completions", json=ask(), headers=bearer(raw))
    assert r.status_code == 401


def test_the_key_cache_remembers_valid_keys_for_its_ttl(store: KeyStore) -> None:
    store.create_team("t")
    raw, record = store.create_key("t")
    now = [100.0]
    cache = KeyCache(5, clock=lambda: now[0])
    digest = hash_key(raw)
    caller = store.authenticate(raw)
    assert caller is not None
    cache.put(digest, caller)
    store.revoke(record.prefix)
    assert cache.get(digest) == caller  # revoked, but remembered for up to 5 s
    now[0] += 5
    assert cache.get(digest) is None
    assert cache.get(hash_key("sy-never-seen")) is None


def test_the_key_cache_never_outlives_the_key(store: KeyStore) -> None:
    store.create_team("t")
    raw, _ = store.create_key("t", expires_in=timedelta(days=1))
    caller = store.authenticate(raw)
    assert caller is not None
    cache = KeyCache(60)
    cache.put("d", replace(caller, expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert cache.get("d") is None
    cache.put("d", caller)
    assert cache.get("d") == caller


def test_a_wrong_key_is_never_cached(setup: tuple[TestClient, KeyStore, Upstream]) -> None:
    client, store, _ = setup
    store.create_team("t")
    for _ in range(2):
        r = client.post("/v1/chat/completions", json=ask(), headers=bearer("sy-wrong"))
        assert r.status_code == 401


def test_model_limits(setup: tuple[TestClient, KeyStore, Upstream]) -> None:
    client, store, _ = setup
    store.create_team("search", models=["fake-small"])
    raw, _ = store.create_key("search")
    headers = bearer(raw)

    ids = [m["id"] for m in client.get("/v1/models", headers=headers).json()["data"]]
    assert ids == ["fake-small"]

    assert client.post("/v1/chat/completions", json=ask(), headers=headers).status_code == 200
    r = client.post("/v1/chat/completions", json={**ask(), "model": "fake-large"}, headers=headers)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "model_not_allowed"

    # A restricted key learns nothing about models outside its list.
    r = client.post("/v1/chat/completions", json={**ask(), "model": "nope"}, headers=headers)
    assert r.status_code == 403


def test_openai_sdk_errors(setup: tuple[TestClient, KeyStore, Upstream]) -> None:
    client, store, _ = setup
    store.create_team("search", models=["fake-small"])
    raw, _ = store.create_key("search")

    def sdk(key: str) -> openai.OpenAI:
        return openai.OpenAI(
            base_url="http://testserver/v1", api_key=key, http_client=client, max_retries=0
        )

    reply = sdk(raw).chat.completions.create(
        model="fake-small", messages=[{"role": "user", "content": "hi"}]
    )
    assert reply.choices[0].message.content
    with pytest.raises(openai.AuthenticationError):
        sdk("sy-wrong").models.list()
    with pytest.raises(openai.PermissionDeniedError):
        sdk(raw).chat.completions.create(
            model="fake-large", messages=[{"role": "user", "content": "hi"}]
        )


def test_anthropic_pass_through_uses_the_gateway_key(
    setup: tuple[TestClient, KeyStore, Upstream],
) -> None:
    client, store, upstream = setup
    store.create_team("agents", models=["claude-test"])
    raw, _ = store.create_key("agents")

    def sdk(key: str) -> anthropic.Anthropic:
        return anthropic.Anthropic(
            base_url="http://testserver", api_key=key, http_client=client, max_retries=0
        )

    message = sdk(raw).messages.create(
        model="claude-test", max_tokens=16, messages=[{"role": "user", "content": "hi"}]
    )
    assert message.content[0].type == "text"
    # The caller's gateway key never reaches Anthropic; the gateway's provider key does.
    assert upstream.requests[-1].headers["x-api-key"] == "sk-ant-gateway"

    with pytest.raises(anthropic.AuthenticationError):
        sdk("sy-wrong").messages.create(
            model="claude-test", max_tokens=16, messages=[{"role": "user", "content": "hi"}]
        )
    r = client.post(
        "/v1/messages",
        json={"model": "claude-test", "max_tokens": 8, "messages": []},
        headers={"x-api-key": "sy-wrong"},
    )
    assert r.json() == {
        "type": "error",
        "error": {"type": "authentication_error", "message": r.json()["error"]["message"]},
    }
    other, _ = store.create_key("agents", models=[])
    with pytest.raises(anthropic.PermissionDeniedError):
        sdk(other).messages.create(
            model="claude-test", max_tokens=16, messages=[{"role": "user", "content": "hi"}]
        )
