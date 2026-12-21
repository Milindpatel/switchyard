"""An offline provider: deterministic answers, realistic usage numbers, injectable faults.

It lets the tests, CI and demos run with no API key and no network, and it is the baseline the
overhead benchmark measures the gateway against.
"""

import asyncio
import itertools
import math
from collections.abc import AsyncGenerator
from typing import Literal

from switchyard.providers.base import Completion, Delta, ProviderError, StreamEvent, StreamUsage
from switchyard.schemas import ChatCompletionRequest

# Rough OpenAI-style accounting: about four characters a token, plus a few tokens of framing
# per message. Close enough for budgets and dashboards; real providers report exact counts.
CHARS_PER_TOKEN = 4
MESSAGE_OVERHEAD_TOKENS = 3


def count_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN) if text else 0


class FakeProvider:
    name = "fake"

    def __init__(
        self,
        models: list[str] | None = None,
        *,
        latency_ms: int = 0,
        fail_every: int = 0,
        fail_after_chunks: int = 0,
    ) -> None:
        self._models = list(models or ["fake-small", "fake-large"])
        self.latency_ms = latency_ms
        self.fail_every = fail_every
        self.fail_after_chunks = fail_after_chunks
        self._calls = itertools.count(1)

    def models(self) -> list[str]:
        return list(self._models)

    async def aclose(self) -> None:
        return None

    async def complete(self, request: ChatCompletionRequest) -> Completion:
        call = next(self._calls)
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000)
        if self.fail_every and call % self.fail_every == 0:
            raise ProviderError(
                f"injected fault on call {call}",
                provider=self.name,
                status=503,
                code="provider_unavailable",
            )

        prompt_tokens = sum(
            count_tokens(m.text()) + MESSAGE_OVERHEAD_TOKENS for m in request.messages
        )
        last_user = next((m.text() for m in reversed(request.messages) if m.role == "user"), "")
        text = f"Offline answer from {request.model}. You asked: {last_user.strip()}"

        finish: Literal["stop", "length"] = "stop"
        limit = request.token_limit()
        if limit is not None and count_tokens(text) > limit:
            text = text[: limit * CHARS_PER_TOKEN].rstrip()
            finish = "length"

        return Completion(
            text=text,
            model=request.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=count_tokens(text),
            finish_reason=finish,
        )

    async def stream(self, request: ChatCompletionRequest) -> AsyncGenerator[StreamEvent, None]:
        """The same answer as `complete`, a word per chunk. `fail_after_chunks` breaks the
        stream after that many chunks, which is the case failover must not retry."""
        result = await self.complete(request)
        for i, word in enumerate((result.text or "").split(" ")):
            if self.fail_after_chunks and i == self.fail_after_chunks:
                raise ProviderError(
                    f"injected fault after {i} chunks",
                    provider=self.name,
                    status=503,
                    code="provider_unavailable",
                )
            yield Delta({"content": word if i == 0 else " " + word})
        yield Delta({}, result.finish_reason)
        yield StreamUsage(result.model, result.prompt_tokens, result.completion_tokens)
