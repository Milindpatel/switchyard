"""What a call cost, from a price table in TOML. Money is Decimal throughout, never float."""

import tomllib
from dataclasses import dataclass
from decimal import Decimal
from importlib import resources
from pathlib import Path

from switchyard.tokens import TokenUsage

MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens."""

    input: Decimal
    output: Decimal
    cache_read: Decimal | None = None
    cache_write: Decimal | None = None

    def cost(self, usage: TokenUsage) -> Decimal:
        cache_read = self.input if self.cache_read is None else self.cache_read
        cache_write = self.input if self.cache_write is None else self.cache_write
        return (
            usage.fresh_input * self.input
            + usage.completion * self.output
            + usage.cache_read * cache_read
            + usage.cache_write * cache_write
        ) / MILLION


class PriceTable:
    def __init__(self, prices: dict[str, Price]) -> None:
        self.prices = dict(prices)

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PriceTable":
        """Read a price file; with no path, the bundled one that prices the offline models."""
        if path is None:
            text = resources.files("switchyard").joinpath("prices.toml").read_text()
        else:
            text = Path(path).read_text()
        data = tomllib.loads(text, parse_float=Decimal)
        prices: dict[str, Price] = {}
        for model, row in (data.get("models") or {}).items():
            unknown = set(row) - {"input", "output", "cache_read", "cache_write"}
            if unknown or "input" not in row or "output" not in row:
                raise ValueError(
                    f"price for {model!r} needs input and output, and nothing else but "
                    f"cache_read and cache_write (got {sorted(row)})"
                )
            values = {k: Decimal(str(v)) for k, v in row.items()}
            if any(v < 0 for v in values.values()):
                raise ValueError(f"price for {model!r} is negative")
            prices[model] = Price(**values)
        return cls(prices)

    def get(self, model: str) -> Price | None:
        return self.prices.get(model)

    def cost(self, usage: TokenUsage, *, answered: str, asked: str) -> Decimal | None:
        """Priced by the model that answered, which can differ from the one asked for (a dated
        version, or a provider's fallback); by the requested model if only that is listed."""
        price = self.get(answered) or self.get(asked)
        return None if price is None else price.cost(usage)
