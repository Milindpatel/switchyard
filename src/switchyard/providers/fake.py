"""An offline provider: deterministic answers, realistic usage numbers, injectable faults.

It lets the tests, CI and demos run with no API key and no network, and it is the baseline the
overhead benchmark measures the gateway against.
"""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Sequence
from typing import Literal

from switchyard.providers.base import Completion, Delta, ProviderError, StreamEvent, StreamUsage
from switchyard.schemas import ChatCompletionRequest
from switchyard.tokens import CHARS_PER_TOKEN, count_tokens, estimate_prompt

# Rough OpenAI-style accounting: about four characters a token, plus a few tokens of framing
# per message. Close enough for limits and dashboards; real providers report exact counts.

# What a scripted call can do. Each call takes the next fault from the script, then "ok" once
# the script runs out, so a test can say exactly which attempt fails and how.
FAULTS = ("ok", "timeout", "429", "500", "503", "400", "midstream")


class FakeProvider:
    def __init__(
        self,
        models: list[str] | None = None,
        *,
        name: str = "fake",
        latency_ms: int = 0,
        fail_every: int = 0,
        fail_after_chunks: int = 0,
        faults: Sequence[str] = (),
        hang_s: float = 3600.0,
    ) -> None:
        unknown = [f for f in faults if f not in FAULTS]
        if unknown:
            raise ValueError(f"unknown fake faults {unknown}; choose from {list(FAULTS)}")
        self.name = name
        self._models = list(models or ["fake-small", "fake-large"])
        self.latency_ms = latency_ms
        self.fail_every = fail_every
        self.fail_after_chunks = fail_after_chunks
        self.faults: deque[str] = deque(faults)
        self.hang_s = hang_s  # how long a "timeout" fault hangs before giving up by itself
        self.calls = 0

    def models(self) -> list[str]:
        return list(self._models)

    async def aclose(self) -> None:
        return None

    async def _start(self) -> str:
        """Count the call, wait out the latency, and raise whatever fault it was scripted for.
        Returns "ok" or "midstream", the two faults that still produce an answer."""
        self.calls += 1
        fault = self.faults.popleft() if self.faults else "ok"
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000)
        if fault == "timeout":
            await asyncio.sleep(self.hang_s)
            raise ProviderError("injected hang", provider=self.name, status=504, code="timeout")
        if fault == "429":
            raise ProviderError(
                "injected rate limit", provider=self.name, status=429, code="rate_limited"
            )
        if fault == "500":
            raise ProviderError("injected server error", provider=self.name, code="provider_error")
        if fault == "400":
            raise ProviderError(
                "injected bad request",
                provider=self.name,
                status=400,
                code="provider_rejected",
                retryable=False,
            )
        if fault == "503" or (self.fail_every and self.calls % self.fail_every == 0):
            raise ProviderError(
                f"injected fault on call {self.calls}",
                provider=self.name,
                status=503,
                code="provider_unavailable",
            )
        return fault

    def _answer(self, request: ChatCompletionRequest) -> Completion:
        prompt_tokens = estimate_prompt(request)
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

    async def complete(self, request: ChatCompletionRequest) -> Completion:
        await self._start()
        return self._answer(request)

    async def stream(self, request: ChatCompletionRequest) -> AsyncGenerator[StreamEvent, None]:
        """The same answer as `complete`, a word per chunk. A fault raised before the first
        chunk can be retried elsewhere; "midstream" and `fail_after_chunks` break the stream
        after it started, which is the case failover must not retry."""
        fault = await self._start()
        result = self._answer(request)
        break_after = 1 if fault == "midstream" else self.fail_after_chunks
        for i, word in enumerate((result.text or "").split(" ")):
            if break_after and i == break_after:
                raise ProviderError(
                    f"injected fault after {i} chunks",
                    provider=self.name,
                    status=503,
                    code="provider_unavailable",
                )
            yield Delta({"content": word if i == 0 else " " + word})
        yield Delta({}, result.finish_reason)
        yield StreamUsage(result.model, result.prompt_tokens, result.completion_tokens)
