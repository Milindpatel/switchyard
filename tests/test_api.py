from fastapi.testclient import TestClient

from switchyard.app import create_app
from switchyard.config import Settings
from tests.conftest import ask


def assert_openai_error(body: dict[str, object], type_: str, code: str | None) -> None:
    error = body["error"]
    assert isinstance(error, dict)
    assert set(error) == {"message", "type", "param", "code"}
    assert error["type"] == type_
    assert error["code"] == code
    assert error["message"]


def test_healthz(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["providers"] == ["fake"]


def test_models_lists_every_served_model(client: TestClient) -> None:
    r = client.get("/v1/models")
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == ["fake-large", "fake-small"]
    assert all(m["object"] == "model" and m["owned_by"] == "fake" for m in body["data"])


def test_chat_completion_has_the_openai_shape(client: TestClient) -> None:
    r = client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["id"].startswith("chatcmpl-")
    assert body["model"] == "fake-small"
    choice = body["choices"][0]
    assert choice["message"]["role"] == "assistant"
    assert "What is a canary deploy?" in choice["message"]["content"]
    assert choice["finish_reason"] == "stop"
    usage = body["usage"]
    assert usage["prompt_tokens"] > 0 and usage["completion_tokens"] > 0
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert r.headers["x-switchyard-provider"] == "fake"


def test_answers_are_deterministic(client: TestClient) -> None:
    first = client.post("/v1/chat/completions", json=ask()).json()
    second = client.post("/v1/chat/completions", json=ask()).json()
    assert first["choices"] == second["choices"]
    assert first["usage"] == second["usage"]
    assert first["id"] != second["id"]


def test_multipart_content_is_read_as_text(client: TestClient) -> None:
    parts = [{"type": "text", "text": "first part"}, {"type": "text", "text": "second part"}]
    payload = {"model": "fake-small", "messages": [{"role": "user", "content": parts}]}
    r = client.post("/v1/chat/completions", json=payload)
    assert r.status_code == 200
    assert "first part second part" in r.json()["choices"][0]["message"]["content"]


def test_token_limit_cuts_the_answer(client: TestClient) -> None:
    for field in ("max_tokens", "max_completion_tokens"):
        body = client.post("/v1/chat/completions", json=ask(**{field: 3})).json()
        assert body["choices"][0]["finish_reason"] == "length"
        assert body["usage"]["completion_tokens"] <= 3


def test_unknown_fields_are_accepted(client: TestClient) -> None:
    r = client.post("/v1/chat/completions", json=ask(top_p=0.9, seed=7, metadata={"a": "b"}))
    assert r.status_code == 200


def test_request_id_is_echoed_or_minted(client: TestClient) -> None:
    r = client.post("/v1/chat/completions", json=ask(), headers={"x-request-id": "abc123"})
    assert r.headers["x-request-id"] == "abc123"
    minted = client.get("/healthz").headers["x-request-id"]
    assert len(minted) == 32


def test_unknown_model_is_a_404_in_openai_shape(client: TestClient) -> None:
    r = client.post("/v1/chat/completions", json={**ask(), "model": "gpt-nope"})
    assert r.status_code == 404
    assert_openai_error(r.json(), "invalid_request_error", "model_not_found")
    assert r.json()["error"]["param"] == "model"


def test_validation_errors_are_400_in_openai_shape(client: TestClient) -> None:
    r = client.post("/v1/chat/completions", json={"model": "fake-small", "messages": []})
    assert r.status_code == 400
    assert_openai_error(r.json(), "invalid_request_error", None)
    assert r.json()["error"]["param"] == "messages"

    r = client.post("/v1/chat/completions", json=ask(temperature=5))
    assert r.status_code == 400
    assert r.json()["error"]["param"] == "temperature"


def test_streaming_is_refused_until_it_is_built(client: TestClient) -> None:
    r = client.post("/v1/chat/completions", json=ask(stream=True))
    assert r.status_code == 400
    assert_openai_error(r.json(), "invalid_request_error", "stream_unsupported")


def test_injected_fault_is_a_503_in_openai_shape() -> None:
    client = TestClient(create_app(Settings(fake_fail_every=2)))
    assert client.post("/v1/chat/completions", json=ask()).status_code == 200
    r = client.post("/v1/chat/completions", json=ask())
    assert r.status_code == 503
    assert_openai_error(r.json(), "api_error", "provider_unavailable")
    assert client.post("/v1/chat/completions", json=ask()).status_code == 200


def test_unknown_route_is_a_404_in_openai_shape(client: TestClient) -> None:
    r = client.get("/v1/nothing-here")
    assert r.status_code == 404
    assert_openai_error(r.json(), "invalid_request_error", None)
