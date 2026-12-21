import json

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings
from switchyard.providers import OpenAICompatibleProvider
from tests.mock_upstream import Upstream, openai_completion, openai_stream


def gateway(upstream: Upstream, api_key: str | None = "sk-gateway") -> TestClient:
    provider = OpenAICompatibleProvider(
        "openai",
        base_url="https://api.openai.test/v1",
        api_key=api_key,
        models=["gpt-test"],
        transport=upstream.transport(),
    )
    return TestClient(create_app(Settings(require_keys=False), providers=[provider]))


def ask(**extra: object) -> dict[str, object]:
    return {"model": "gpt-test", "messages": [{"role": "user", "content": "hi"}], **extra}


def test_forwards_the_request_with_the_gateway_key() -> None:
    up = Upstream(lambda _: httpx.Response(200, json=openai_completion()))
    r = gateway(up).post(
        "/v1/chat/completions",
        json=ask(seed=7, response_format={"type": "json_object"}),
        headers={"authorization": "Bearer caller-key"},
    )
    assert r.status_code == 200
    sent = up.requests[-1]
    assert str(sent.url) == "https://api.openai.test/v1/chat/completions"
    assert sent.headers["authorization"] == "Bearer sk-gateway"
    body = up.last_json
    assert body["stream"] is False
    assert body["seed"] == 7 and body["response_format"] == {"type": "json_object"}
    assert "stream_options" not in body


def test_maps_the_answer_and_its_usage() -> None:
    up = Upstream(lambda _: httpx.Response(200, json=openai_completion("hello there")))
    body = gateway(up).post("/v1/chat/completions", json=ask()).json()
    assert body["model"] == "gpt-test-2026"  # the model that answered, not the one asked for
    assert body["choices"][0]["message"]["content"] == "hello there"
    assert body["usage"] == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


def test_tool_calls_come_back_untouched() -> None:
    calls = [{"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    up = Upstream(
        lambda _: httpx.Response(200, json=openai_completion(None, tool_calls=calls))  # type: ignore[arg-type]
    )
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}]
    body = gateway(up).post("/v1/chat/completions", json=ask(tools=tools)).json()
    assert up.last_json["tools"] == tools
    assert body["choices"][0]["message"]["tool_calls"] == calls
    assert body["choices"][0]["finish_reason"] == "tool_calls"


def test_ollama_style_provider_sends_no_key() -> None:
    up = Upstream(lambda _: httpx.Response(200, json=openai_completion()))
    gateway(up, api_key=None).post("/v1/chat/completions", json=ask())
    assert "authorization" not in up.requests[-1].headers


@pytest.mark.parametrize(
    ("upstream_status", "status", "code"),
    [
        (429, 429, "rate_limited"),
        (401, 502, "provider_auth_failed"),
        (404, 502, "provider_not_found"),
        (400, 400, "provider_rejected"),
        (500, 502, "provider_error"),
        (503, 503, "provider_unavailable"),
    ],
)
def test_upstream_errors_are_mapped(upstream_status: int, status: int, code: str) -> None:
    error = {"error": {"message": "upstream says no", "type": "x"}}
    up = Upstream(lambda _: httpx.Response(upstream_status, json=error))
    r = gateway(up).post("/v1/chat/completions", json=ask())
    assert r.status_code == status
    assert r.json()["error"]["code"] == code
    if upstream_status == 401:
        # The gateway's key problem is not the caller's, and nothing about it leaks.
        assert "upstream says no" not in r.json()["error"]["message"]
    else:
        assert "upstream says no" in r.json()["error"]["message"]


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (httpx.ReadTimeout("slow"), 504, "timeout"),
        (httpx.ConnectError("refused"), 502, "provider_unreachable"),
    ],
)
def test_network_failures_are_mapped(exc: Exception, status: int, code: str) -> None:
    def fail(_: httpx.Request) -> httpx.Response:
        raise exc

    r = gateway(Upstream(fail)).post("/v1/chat/completions", json=ask())
    assert r.status_code == status
    assert r.json()["error"]["code"] == code


def test_streaming_relays_deltas_and_always_asks_for_usage() -> None:
    up = Upstream(
        lambda _: httpx.Response(
            200,
            content=openai_stream(["Hel", "lo"]),
            headers={"content-type": "text/event-stream"},
        )
    )
    client = gateway(up)
    sdk = openai.OpenAI(
        base_url="http://testserver/v1", api_key="x", http_client=client, max_retries=0
    )
    chunks = list(
        sdk.chat.completions.create(
            model="gpt-test",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            stream_options={"include_usage": True},
        )
    )
    assert up.last_json["stream"] is True
    assert up.last_json["stream_options"] == {"include_usage": True}
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == "Hello"
    finishes = [c.choices[0].finish_reason for c in chunks if c.choices]
    assert finishes[-1] == "stop"
    assert chunks[-1].usage is not None and chunks[-1].usage.completion_tokens == 2


def test_streaming_error_before_the_first_byte_is_an_http_error() -> None:
    up = Upstream(lambda _: httpx.Response(429, json={"error": {"message": "slow down"}}))
    r = gateway(up).post("/v1/chat/completions", json=ask(stream=True))
    assert r.status_code == 429
    assert json.loads(r.content)["error"]["code"] == "rate_limited"
