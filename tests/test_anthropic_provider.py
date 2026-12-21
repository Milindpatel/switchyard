import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings
from switchyard.providers import AnthropicProvider, ProviderError
from switchyard.providers.anthropic import to_messages_request
from switchyard.schemas import ChatCompletionRequest
from tests.mock_upstream import Upstream, anthropic_message, anthropic_stream, sse_body


def provider(upstream: Upstream) -> AnthropicProvider:
    return AnthropicProvider(
        api_key="sk-ant-gateway",
        models=["claude-test"],
        base_url="https://api.anthropic.test",
        default_max_tokens=1024,
        transport=upstream.transport(),
    )


def gateway(upstream: Upstream) -> TestClient:
    return TestClient(create_app(Settings(require_keys=False), providers=[provider(upstream)]))


def req(**fields: object) -> ChatCompletionRequest:
    base: dict[str, object] = {
        "model": "claude-test",
        "messages": [{"role": "user", "content": "hi"}],
    }
    return ChatCompletionRequest.model_validate({**base, **fields})


# ---- translation of the request ------------------------------------------------------------


def test_system_messages_become_the_system_prompt() -> None:
    body = to_messages_request(
        req(
            messages=[
                {"role": "system", "content": "Be brief."},
                {"role": "developer", "content": "Use plain words."},
                {"role": "user", "content": "hi"},
            ]
        ),
        1024,
    )
    assert body["system"] == "Be brief.\n\nUse plain words."
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["max_tokens"] == 1024


def test_turns_from_the_same_role_are_merged() -> None:
    body = to_messages_request(
        req(
            messages=[
                {"role": "user", "content": "one"},
                {"role": "user", "content": "two"},
                {"role": "assistant", "content": "ok"},
            ]
        ),
        1024,
    )
    assert body["messages"] == [
        {"role": "user", "content": "one\n\ntwo"},
        {"role": "assistant", "content": "ok"},
    ]


def test_sampling_fields_are_translated() -> None:
    body = to_messages_request(
        req(max_tokens=50, temperature=0.2, top_p=0.9, stop="END", user="u1"), 1024
    )
    assert body["max_tokens"] == 50
    assert body["temperature"] == 0.2 and body["top_p"] == 0.9
    assert body["stop_sequences"] == ["END"]
    assert body["metadata"] == {"user_id": "u1"}


@pytest.mark.parametrize(
    "fields",
    [
        {"temperature": 1.5},
        {"tools": [{"type": "function", "function": {"name": "f"}}]},
        {"messages": [{"role": "tool", "content": "x", "tool_call_id": "1"}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": "data:,"}}],
                }
            ]
        },
        {"messages": [{"role": "system", "content": "only a system prompt"}]},
    ],
)
def test_what_cannot_be_translated_is_a_clear_400(fields: dict[str, object]) -> None:
    with pytest.raises(ProviderError) as info:
        to_messages_request(req(**fields), 1024)
    assert info.value.status == 400
    assert not info.value.retryable


# ---- through the gateway -------------------------------------------------------------------


def test_completion_through_the_gateway() -> None:
    up = Upstream(lambda _: httpx.Response(200, json=anthropic_message("hello")))
    r = gateway(up).post(
        "/v1/chat/completions",
        json={"model": "claude-test", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200
    sent = up.requests[-1]
    assert str(sent.url) == "https://api.anthropic.test/v1/messages"
    assert sent.headers["x-api-key"] == "sk-ant-gateway"
    assert sent.headers["anthropic-version"] == "2023-06-01"
    body = r.json()
    assert body["model"] == "claude-test-5"
    assert body["choices"][0]["message"]["content"] == "hello"
    assert body["choices"][0]["finish_reason"] == "stop"
    # Cache writes and reads count as prompt tokens.
    assert body["usage"] == {"prompt_tokens": 125, "completion_tokens": 8, "total_tokens": 133}


@pytest.mark.parametrize(
    ("stop", "finish"), [("max_tokens", "length"), ("refusal", "content_filter")]
)
def test_stop_reasons_are_mapped(stop: str, finish: str) -> None:
    up = Upstream(lambda _: httpx.Response(200, json=anthropic_message(stop=stop)))
    r = gateway(up).post(
        "/v1/chat/completions",
        json={"model": "claude-test", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.json()["choices"][0]["finish_reason"] == finish


def test_overloaded_is_a_retryable_503() -> None:
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    up = Upstream(lambda _: httpx.Response(529, json=error))
    r = gateway(up).post(
        "/v1/chat/completions",
        json={"model": "claude-test", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "provider_unavailable"


def test_streaming_is_translated_to_openai_chunks() -> None:
    up = Upstream(
        lambda _: httpx.Response(
            200,
            content=anthropic_stream(["Hel", "lo"]),
            headers={"content-type": "text/event-stream"},
        )
    )
    sdk = openai.OpenAI(
        base_url="http://testserver/v1", api_key="x", http_client=gateway(up), max_retries=0
    )
    chunks = list(
        sdk.chat.completions.create(
            model="claude-test",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            stream_options={"include_usage": True},
        )
    )
    assert up.last_json["stream"] is True
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == "Hello"
    assert [c.choices[0].finish_reason for c in chunks if c.choices][-1] == "stop"
    usage = chunks[-1].usage
    assert usage is not None
    assert (usage.prompt_tokens, usage.completion_tokens) == (120, 2)
    assert chunks[-1].model == "claude-test-5"


def test_an_error_event_mid_stream_reaches_the_caller() -> None:
    body = anthropic_stream(["Hel"]).split(b"event: content_block_stop")[0] + sse_body(
        [("error", {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})]
    )
    up = Upstream(
        lambda _: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
    )
    sdk = openai.OpenAI(
        base_url="http://testserver/v1", api_key="x", http_client=gateway(up), max_retries=0
    )
    stream = sdk.chat.completions.create(
        model="claude-test", messages=[{"role": "user", "content": "hi"}], stream=True
    )
    with pytest.raises(openai.APIError, match="busy"):
        for _ in stream:
            pass
