"""Streaming through the gateway with the offline provider."""

import json

import openai
import pytest
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings
from tests.conftest import ask


def events(raw: str) -> list[str]:
    return [line.removeprefix("data: ") for line in raw.split("\n\n") if line]


def test_sse_framing(client: TestClient) -> None:
    r = client.post("/v1/chat/completions", json=ask("one two three", stream=True))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    data = events(r.text)
    assert data[-1] == "[DONE]"
    chunks = [json.loads(d) for d in data[:-1]]
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert len({c["id"] for c in chunks}) == 1
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert text.endswith("You asked: one two three")
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


def test_usage_chunk_only_when_asked(client: TestClient) -> None:
    plain = [
        json.loads(d)
        for d in events(client.post("/v1/chat/completions", json=ask(stream=True)).text)[:-1]
    ]
    assert all("usage" not in c for c in plain)

    asked = client.post(
        "/v1/chat/completions", json=ask(stream=True, stream_options={"include_usage": True})
    )
    last = json.loads(events(asked.text)[-2])
    assert last["choices"] == []
    assert last["usage"]["total_tokens"] == (
        last["usage"]["prompt_tokens"] + last["usage"]["completion_tokens"]
    )


def test_streamed_and_plain_answers_match(client: TestClient) -> None:
    plain = client.post("/v1/chat/completions", json=ask()).json()
    sdk = openai.OpenAI(base_url="http://testserver/v1", api_key="x", http_client=client)
    streamed = "".join(
        c.choices[0].delta.content or ""
        for c in sdk.chat.completions.create(
            model="fake-small",
            messages=[{"role": "user", "content": "What is a canary deploy?"}],
            stream=True,
        )
        if c.choices
    )
    assert streamed == plain["choices"][0]["message"]["content"]


def test_failure_before_the_first_byte_is_a_normal_http_error() -> None:
    client = TestClient(create_app(Settings(require_keys=False, fake_fail_every=1)))
    r = client.post("/v1/chat/completions", json=ask(stream=True))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "provider_unavailable"


def test_failure_mid_stream_is_sent_in_the_stream() -> None:
    client = TestClient(create_app(Settings(require_keys=False, fake_fail_after_chunks=2)))
    r = client.post("/v1/chat/completions", json=ask(stream=True))
    assert r.status_code == 200  # the status line was already sent
    data = events(r.text)
    assert "[DONE]" not in data
    assert json.loads(data[-1])["error"]["code"] == "provider_unavailable"

    sdk = openai.OpenAI(
        base_url="http://testserver/v1", api_key="x", http_client=client, max_retries=0
    )
    with pytest.raises(openai.APIError, match="mid-stream"):
        for _ in sdk.chat.completions.create(
            model="fake-small", messages=[{"role": "user", "content": "a b c d"}], stream=True
        ):
            pass
