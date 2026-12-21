"""The router on its own: route files, circuit breakers and the retry policy."""

from pathlib import Path

import pytest

from switchyard.providers import FakeProvider, ProviderError
from switchyard.registry import Registry
from switchyard.routing import Breaker, Circuit, RetryPolicy, Router, Target, load_aliases

pytestmark = pytest.mark.anyio


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def providers() -> list[FakeProvider]:
    return [FakeProvider(["p-small"], name="primary"), FakeProvider(["b-small"], name="backup")]


def router(aliases: dict[str, list[str]], **policy: int) -> Router:
    async def no_sleep(_: float) -> None:
        return None

    return Router(Registry(providers()), aliases, RetryPolicy(**policy), sleep=no_sleep)  # type: ignore[arg-type]


def test_a_routes_file_is_read_and_checked(tmp_path: Path) -> None:
    path = tmp_path / "routes.toml"
    path.write_text('[aliases]\nfast = ["primary/p-small", "backup/b-small"]\n')
    r = router(load_aliases(path))
    assert [t.label for t in r.resolve("fast").targets] == ["primary/p-small", "backup/b-small"]
    # A plain model is a route of one.
    assert [t.label for t in r.resolve("b-small").targets] == ["backup/b-small"]
    assert load_aliases(None) == {}


@pytest.mark.parametrize(
    ("aliases", "message"),
    [
        ({"p-small": ["backup/b-small"]}, "same name as a served model"),
        ({"fast": []}, "no targets"),
        ({"fast": ["p-small"]}, 'not "provider/model"'),
        ({"fast": ["openai/gpt-4.1"]}, "provider 'openai' is not configured"),
        ({"fast": ["backup/p-small"]}, "backup does not serve 'p-small'"),
    ],
)
def test_a_bad_route_stops_start_up(aliases: dict[str, list[str]], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        router(aliases)


def test_a_bad_routes_file_stops_start_up(tmp_path: Path) -> None:
    path = tmp_path / "routes.toml"
    path.write_text('[routes]\nfast = ["primary/p-small"]\n')
    with pytest.raises(ValueError, match="unknown sections"):
        load_aliases(path)
    path.write_text('[aliases]\nfast = "primary/p-small"\n')
    with pytest.raises(ValueError, match="must be a list"):
        load_aliases(path)


def test_the_breaker_opens_probes_and_closes() -> None:
    clock = Clock()
    breaker = Breaker(threshold=3, open_s=30, clock=clock)
    for _ in range(2):
        assert breaker.allow()
        breaker.failure()
    assert breaker.state is Circuit.CLOSED
    breaker.success()  # a success resets the count: only failures in a row open it
    for _ in range(3):
        assert breaker.allow()
        breaker.failure()
    assert breaker.state is Circuit.OPEN and not breaker.allow()
    assert breaker.retry_after() == 30

    clock.now += 30
    assert breaker.allow()  # the probe
    assert breaker.state is Circuit.HALF_OPEN
    assert not breaker.allow()  # one probe at a time
    breaker.success()
    assert breaker.state is Circuit.CLOSED and breaker.allow()


def test_a_failed_probe_opens_the_circuit_again() -> None:
    clock = Clock()
    breaker = Breaker(threshold=1, open_s=10, clock=clock)
    breaker.failure()
    clock.now += 10
    assert breaker.allow()
    breaker.failure()
    assert breaker.state is Circuit.OPEN and breaker.retry_after() == 10


def test_a_probe_that_ends_without_an_answer_frees_the_slot() -> None:
    clock = Clock()
    breaker = Breaker(threshold=1, open_s=10, clock=clock)
    breaker.failure()
    clock.now += 10
    assert breaker.allow()
    breaker.release()
    assert breaker.state is Circuit.HALF_OPEN and breaker.allow()


async def test_attempts_stop_at_the_cap() -> None:
    r = router({"fast": ["primary/p-small", "backup/b-small"]}, max_attempts=3)
    seen: list[str] = []

    async def fail(target: Target) -> None:
        seen.append(target.provider.name)
        raise ProviderError("down", provider=target.provider.name, status=503)

    with pytest.raises(ProviderError):
        await r.run(r.resolve("fast"), fail)
    assert seen == ["primary", "primary", "backup"]


async def test_backoff_doubles_between_retries_on_one_target() -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    r = Router(
        Registry(providers()),  # type: ignore[arg-type]
        {},
        RetryPolicy(attempts_per_target=3, max_attempts=3, backoff_ms=100),
        sleep=sleep,
    )

    async def fail(target: Target) -> None:
        raise ProviderError("down", provider=target.provider.name, status=503)

    with pytest.raises(ProviderError):
        await r.run(r.resolve("p-small"), fail)
    assert len(waits) == 2
    assert 0.05 <= waits[0] <= 0.1 and 0.1 <= waits[1] <= 0.2  # jittered between half and full
