from decimal import Decimal
from pathlib import Path

import pytest

from switchyard.pricing import Price, PriceTable
from switchyard.tokens import TokenUsage


def test_bundled_table_prices_the_offline_models() -> None:
    table = PriceTable.load()
    assert set(table.prices) == {"fake-small", "fake-large"}
    assert table.prices["fake-small"] == Price(Decimal("1.00"), Decimal("2.00"))


def test_cost_prices_each_kind_of_token() -> None:
    price = Price(
        Decimal("5"), Decimal("25"), cache_read=Decimal("0.5"), cache_write=Decimal("6.25")
    )
    usage = TokenUsage(
        prompt=1_000_000 + 200_000 + 100_000,
        completion=10_000,
        cache_read=200_000,
        cache_write=100_000,
    )
    # 1M fresh input at $5, 10k output at $25/M, 200k cache reads at $0.50/M, 100k writes at $6.25/M
    assert price.cost(usage) == Decimal("5") + Decimal("0.25") + Decimal("0.1") + Decimal("0.625")


def test_cache_prices_default_to_input() -> None:
    usage = TokenUsage(prompt=300, completion=0, cache_read=100, cache_write=100)
    assert Price(Decimal("1"), Decimal("1")).cost(usage) == Decimal("0.0003")


def test_answered_model_is_priced_first() -> None:
    table = PriceTable(
        {"a": Price(Decimal("1"), Decimal("1")), "a-2026": Price(Decimal("2"), Decimal("2"))}
    )
    usage = TokenUsage(prompt=1_000_000)
    assert table.cost(usage, answered="a-2026", asked="a") == Decimal("2")
    assert table.cost(usage, answered="a-unlisted", asked="a") == Decimal("1")
    assert table.cost(usage, answered="x", asked="y") is None


def test_loading_a_file(tmp_path: Path) -> None:
    path = tmp_path / "p.toml"
    path.write_text('[models."m"]\ninput = 0.15\noutput = 0.6\ncache_read = 0.075\n')
    price = PriceTable.load(path).prices["m"]
    assert price == Price(Decimal("0.15"), Decimal("0.6"), cache_read=Decimal("0.075"))


@pytest.mark.parametrize(
    "row", ["input = 1", "input = 1\noutput = 1\nbogus = 2", "input = -1\noutput = 1"]
)
def test_bad_rows_are_refused(tmp_path: Path, row: str) -> None:
    path = tmp_path / "p.toml"
    path.write_text(f'[models."m"]\n{row}\n')
    with pytest.raises(ValueError):
        PriceTable.load(path)
