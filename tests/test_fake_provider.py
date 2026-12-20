import asyncio

import pytest

from switchyard.providers import FakeProvider, ProviderError
from switchyard.providers.fake import count_tokens
from switchyard.schemas import ChatCompletionRequest


def request(text: str) -> ChatCompletionRequest:
    return ChatCompletionRequest(model="fake-small", messages=[{"role": "user", "content": text}])


def test_count_tokens() -> None:
    assert count_tokens("") == 0
    assert count_tokens("abcd") == 1
    assert count_tokens("abcde") == 2


def test_prompt_tokens_include_message_overhead() -> None:
    result = asyncio.run(FakeProvider().complete(request("abcd")))
    assert result.prompt_tokens == 1 + 3


def test_fail_every_is_deterministic() -> None:
    provider = FakeProvider(fail_every=3)
    outcomes = []
    for _ in range(6):
        try:
            asyncio.run(provider.complete(request("hi")))
            outcomes.append("ok")
        except ProviderError as exc:
            assert exc.status == 503 and exc.retryable
            outcomes.append("fail")
    assert outcomes == ["ok", "ok", "fail", "ok", "ok", "fail"]


def test_latency_is_applied() -> None:
    provider = FakeProvider(latency_ms=50)

    async def timed() -> float:
        loop = asyncio.get_running_loop()
        start = loop.time()
        await provider.complete(request("hi"))
        return loop.time() - start

    assert asyncio.run(timed()) >= 0.045


@pytest.mark.parametrize("limit", [1, 2, 5])
def test_token_limit(limit: int) -> None:
    req = ChatCompletionRequest(
        model="fake-small", messages=[{"role": "user", "content": "x" * 400}], max_tokens=limit
    )
    result = asyncio.run(FakeProvider().complete(req))
    assert result.finish_reason == "length"
    assert result.completion_tokens <= limit
