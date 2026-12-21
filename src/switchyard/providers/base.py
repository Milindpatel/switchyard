"""What every provider adapter implements, and the events a streamed answer is made of."""

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, Protocol

from switchyard.schemas import ChatCompletionRequest


@dataclass(frozen=True)
class Completion:
    model: str  # the model that actually answered, which is what gets priced
    prompt_tokens: int
    completion_tokens: int
    text: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    finish_reason: str = "stop"
    # Parts of prompt_tokens that were read from or written to a prompt cache.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class Delta:
    """One OpenAI-shaped `choices[0].delta`, with the finish reason on the last one."""

    delta: dict[str, Any]
    finish_reason: str | None = None


@dataclass(frozen=True)
class StreamUsage:
    """Sent once, after the last delta: what the whole streamed answer cost."""

    model: str
    prompt_tokens: int
    completion_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


StreamEvent = Delta | StreamUsage


class ProviderError(Exception):
    """A provider call failed. `retryable` tells the router (milestone 6) whether to fail over."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        status: int = 502,
        code: str = "provider_error",
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status = status
        self.code = code
        self.retryable = retryable


class Provider(Protocol):
    name: str

    def models(self) -> list[str]: ...

    async def complete(self, request: ChatCompletionRequest) -> Completion: ...

    def stream(self, request: ChatCompletionRequest) -> AsyncGenerator[StreamEvent, None]: ...

    async def aclose(self) -> None: ...
