"""/v1/messages: the Anthropic SDK talks to the gateway as if it were Anthropic."""

import json

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings
from switchyard.providers import AnthropicProvider, FakeProvider
from tests.mock_upstream import Upstream, anthropic_message, anthropic_stream


def gateway(upstream: Upstream) -> TestClient:
    claude = AnthropicProvider(
        api_key="sk-ant-gateway",
        models=["claude-test"],
        base_url="https://api.anthropic.test",
        transport=upstream.transport(),
    )
    return TestClient(create_app(Settings(require_keys=False), providers=[claude, FakeProvider()]))


def sdk(client: TestClient) -> anthropic.Anthropic:
    return anthropic.Anthropic(
        base_url="http://testserver", api_key="caller-key", http_client=client, max_retries=0
    )


BODY = {
    "model": "claude-test",
    "max_tokens": 64,
    "thinking": {"type": "adaptive"},
    "system": [{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}],
    "messages": [{"role": "user", "content": "hi"}],
}


def test_body_is_forwarded_byte_for_byte_with_the_gateway_key() -> None:
    up = Upstream(lambda _: httpx.Response(200, json=anthropic_message("hello")))
    raw = json.dumps(BODY).encode()
    r = gateway(up).post(
        "/v1/messages",
        content=raw,
        headers={
            "content-type": "application/json",
            "x-api-key": "caller-key",
            "authorization": "Bearer caller-token",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "some-beta-2026",
            "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
            "cookie": "session=secret",
        },
    )
    assert r.status_code == 200
    assert r.json() == anthropic_message("hello")
    assert r.headers["x-switchyard-provider"] == "anthropic"
    sent = up.requests[-1]
    assert sent.content == raw
    assert sent.headers["x-api-key"] == "sk-ant-gateway"
    assert "authorization" not in sent.headers and "cookie" not in sent.headers
    assert sent.headers["anthropic-beta"] == "some-beta-2026"
    assert sent.headers["traceparent"].startswith("00-0af7")


def test_anthropic_sdk_create() -> None:
    up = Upstream(lambda _: httpx.Response(200, json=anthropic_message("hello")))
    message = sdk(gateway(up)).messages.create(
        model="claude-test", max_tokens=64, messages=[{"role": "user", "content": "hi"}]
    )
    assert message.content[0].type == "text" and message.content[0].text == "hello"
    assert message.usage.cache_read_input_tokens == 100
    assert up.requests[-1].headers["x-api-key"] == "sk-ant-gateway"


def test_anthropic_sdk_stream_is_relayed_unchanged() -> None:
    raw = anthropic_stream(["Hel", "lo"])
    up = Upstream(
        lambda _: httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})
    )
    client = gateway(up)
    r = client.post("/v1/messages", json={**BODY, "stream": True})
    assert r.content == raw

    with sdk(client).messages.stream(
        model="claude-test", max_tokens=64, messages=[{"role": "user", "content": "hi"}]
    ) as stream:
        text = "".join(stream.text_stream)
        final = stream.get_final_message()
    assert text == "Hello"
    assert final.stop_reason == "end_turn"


def test_upstream_errors_pass_through_in_anthropic_shape() -> None:
    error = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
    up = Upstream(lambda _: httpx.Response(429, json=error, headers={"retry-after": "7"}))
    r = gateway(up).post("/v1/messages", json=BODY)
    assert r.status_code == 429
    assert r.json() == error
    assert r.headers["retry-after"] == "7"
    with pytest.raises(anthropic.RateLimitError):
        sdk(gateway(up)).messages.create(
            model="claude-test", max_tokens=8, messages=[{"role": "user", "content": "hi"}]
        )


def test_a_rejected_gateway_key_is_a_502_not_the_callers_401() -> None:
    error = {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}}
    up = Upstream(lambda _: httpx.Response(401, json=error))
    r = gateway(up).post("/v1/messages", json=BODY)
    assert r.status_code == 502
    assert r.json()["type"] == "error"
    assert r.json()["error"]["type"] == "api_error"


def test_unknown_model_and_wrong_provider_in_anthropic_shape() -> None:
    client = gateway(Upstream(lambda _: httpx.Response(500)))
    r = client.post("/v1/messages", json={**BODY, "model": "nope"})
    assert r.status_code == 404
    assert r.json()["error"]["type"] == "not_found_error"
    with pytest.raises(anthropic.NotFoundError):
        sdk(client).messages.create(
            model="nope", max_tokens=8, messages=[{"role": "user", "content": "hi"}]
        )

    r = client.post("/v1/messages", json={**BODY, "model": "fake-small"})
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert "/v1/chat/completions" in r.json()["error"]["message"]


def test_bad_bodies_are_400s() -> None:
    client = gateway(Upstream(lambda _: httpx.Response(500)))
    assert client.post("/v1/messages", content=b"not json").status_code == 400
    r = client.post("/v1/messages", json={"messages": []})
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"
