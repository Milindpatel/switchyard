"""The milestone 1 bar: a stock OpenAI SDK client works by changing only its base URL."""

import socket
import threading
import time
from collections.abc import Iterator

import httpx
import openai
import pytest
import uvicorn
from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings


def test_sdk_through_the_asgi_app() -> None:
    sdk = openai.OpenAI(
        base_url="http://testserver/v1",
        api_key="keys-are-off-in-this-test",
        http_client=TestClient(create_app(Settings(require_keys=False))),
        max_retries=0,
    )
    reply = sdk.chat.completions.create(
        model="fake-large", messages=[{"role": "user", "content": "ping"}]
    )
    assert reply.choices[0].message.content
    assert reply.usage is not None and reply.usage.total_tokens > 0
    assert {m.id for m in sdk.models.list()} == {"fake-small", "fake-large"}
    with pytest.raises(openai.NotFoundError):
        sdk.chat.completions.create(model="missing", messages=[{"role": "user", "content": "x"}])
    with pytest.raises(openai.BadRequestError):
        sdk.chat.completions.create(model="fake-small", messages=[])


@pytest.fixture
def live_url() -> Iterator[str]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(
        create_app(Settings(require_keys=False)), host="127.0.0.1", port=port, log_level="warning"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{url}/healthz").status_code == 200:
                break
        except httpx.TransportError:
            time.sleep(0.05)
    yield url
    server.should_exit = True
    thread.join(timeout=5)


def test_stock_sdk_against_a_running_server(live_url: str) -> None:
    sdk = openai.OpenAI(base_url=f"{live_url}/v1", api_key="keys-are-off-in-this-test")
    reply = sdk.chat.completions.create(
        model="fake-small",
        messages=[
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "How long does a canary run?"},
        ],
    )
    assert "How long does a canary run?" in (reply.choices[0].message.content or "")
    assert reply.choices[0].finish_reason == "stop"
