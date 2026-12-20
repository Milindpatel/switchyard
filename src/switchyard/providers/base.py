"""What every provider adapter implements."""

from dataclasses import dataclass
from typing import Literal, Protocol

from switchyard.schemas import ChatCompletionRequest


@dataclass(frozen=True)
class Completion:
    text: str
    model: str  # the model that actually answered, which is what gets priced
    prompt_tokens: int
    completion_tokens: int
    finish_reason: Literal["stop", "length"] = "stop"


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
