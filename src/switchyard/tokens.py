"""Token estimates for the moment before a provider has counted.

The rate limiter reserves an estimate when a request arrives and settles with the provider's
real count when the answer is done, so these only need to be close, not exact.
"""

import math
from dataclasses import dataclass

from switchyard.schemas import ChatCompletionRequest

CHARS_PER_TOKEN = 4
MESSAGE_OVERHEAD_TOKENS = 3


@dataclass(frozen=True)
class TokenUsage:
    """What one call used. `prompt` includes the cache reads and writes, which are priced apart."""

    prompt: int = 0
    completion: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def total(self) -> int:
        return self.prompt + self.completion

    @property
    def fresh_input(self) -> int:
        return max(0, self.prompt - self.cache_read - self.cache_write)


def count_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN) if text else 0


def estimate_prompt(request: ChatCompletionRequest) -> int:
    return sum(count_tokens(m.text()) + MESSAGE_OVERHEAD_TOKENS for m in request.messages)


def estimate_body(raw: bytes) -> int:
    """For a pass-through body the gateway doesn't parse: its size is a fair upper bound."""
    return math.ceil(len(raw) / CHARS_PER_TOKEN)
