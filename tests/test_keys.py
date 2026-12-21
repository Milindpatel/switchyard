from datetime import timedelta

import pytest

from switchyard.db import now
from switchyard.keys import KEY_PREFIX, KeyStore, NotFound, hash_key, narrow


def test_keys_are_random_and_only_their_hash_is_stored(store: KeyStore) -> None:
    store.create_team("search")
    raw, record = store.create_key("search", name="citewise")
    other, _ = store.create_key("search")
    assert raw != other
    assert raw.startswith(KEY_PREFIX) and len(raw) > 40
    assert record.key_hash == hash_key(raw)
    assert record.prefix == raw[: len(record.prefix)]
    with store.engine.connect() as conn:
        cells = [str(v) for row in conn.exec_driver_sql("SELECT * FROM api_keys") for v in row]
    assert not any(key in cell for cell in cells for key in (raw, other))


def test_authenticate(store: KeyStore) -> None:
    store.create_team("search", models=["a", "b"])
    raw, record = store.create_key("search", models=["b", "c"])
    caller = store.authenticate(raw)
    assert caller is not None
    assert (caller.team, caller.key_prefix) == ("search", record.prefix)
    assert caller.allowed_models == frozenset({"b"})  # a key can narrow, never widen
    assert caller.may_use("b") and not caller.may_use("a") and not caller.may_use("c")


@pytest.mark.parametrize("bad", ["", "nope", "sy-not-a-real-key", "Bearer sy-x"])
def test_unknown_keys_are_refused(store: KeyStore, bad: str) -> None:
    store.create_team("search")
    store.create_key("search")
    assert store.authenticate(bad) is None


def test_revoked_keys_stop_at_once(store: KeyStore) -> None:
    store.create_team("search")
    raw, record = store.create_key("search")
    assert store.authenticate(raw) is not None
    store.revoke(record.prefix)
    assert store.authenticate(raw) is None
    with pytest.raises(NotFound):
        store.revoke("sy-missing")


def test_expired_keys_are_refused(store: KeyStore) -> None:
    store.create_team("search")
    raw, _ = store.create_key("search", expires_in=timedelta(days=1))
    assert store.authenticate(raw) is not None
    assert store.authenticate(raw, at=now() + timedelta(days=1, seconds=1)) is None


def test_last_used_is_written_at_most_once_a_minute(store: KeyStore) -> None:
    store.create_team("search")
    raw, _ = store.create_key("search")
    t0 = now()
    store.authenticate(raw, at=t0)
    store.authenticate(raw, at=t0 + timedelta(seconds=30))
    assert store.list_keys()[0].last_used_at == t0
    store.authenticate(raw, at=t0 + timedelta(minutes=2))
    assert store.list_keys()[0].last_used_at == t0 + timedelta(minutes=2)


def test_teams(store: KeyStore) -> None:
    store.create_team("search")
    with pytest.raises(ValueError, match="already exists"):
        store.create_team("search")
    with pytest.raises(NotFound):
        store.create_key("missing")
    store.set_team_models("search", ["a"])
    raw, _ = store.create_key("search")
    caller = store.authenticate(raw)
    assert caller is not None and caller.allowed_models == frozenset({"a"})
    store.set_team_models("search", None)
    caller = store.authenticate(raw)
    assert caller is not None and caller.allowed_models is None
    assert [t.name for t in store.list_teams()] == ["search"]


def test_list_keys_by_team(store: KeyStore) -> None:
    store.create_team("a")
    store.create_team("b")
    store.create_key("a")
    store.create_key("b")
    store.create_key("b")
    assert len(store.list_keys()) == 3
    assert [k.team.name for k in store.list_keys("b")] == ["b", "b"]


@pytest.mark.parametrize(
    ("team", "key", "expected"),
    [
        (None, None, None),
        (["a", "b"], None, {"a", "b"}),
        (None, ["a"], {"a"}),
        (["a", "b"], ["b", "c"], {"b"}),
        (["a"], [], set()),
    ],
)
def test_narrow(team: list[str] | None, key: list[str] | None, expected: set[str] | None) -> None:
    result = narrow(team, key)
    assert (result is None) if expected is None else (result == frozenset(expected))


def test_spend_report_groups_by_day_team_and_model(store: KeyStore) -> None:
    from decimal import Decimal

    from switchyard.db import UsageEvent

    team = store.create_team("search")
    _, key = store.create_key("search")
    day = now().replace(hour=12)
    for at, model, cost in [
        (day, "a", Decimal("0.5")),
        (day, "a", Decimal("0.25")),
        (day, "b", None),
        (day - timedelta(days=1), "a", Decimal("1")),
    ]:
        store.record_usage(
            UsageEvent(
                at=at,
                team_id=team.id,
                key_id=key.id,
                model=model,
                provider="fake",
                prompt_tokens=10,
                completion_tokens=5,
                cost_usd=cost,
            )
        )
    rows = store.spend_report(day - timedelta(days=7))
    assert [(r.day, r.model, r.calls, r.tokens, r.cost, r.unpriced_calls) for r in rows] == [
        (day.date(), "a", 2, 30, Decimal("0.75"), 0),
        (day.date(), "b", 1, 15, Decimal(0), 1),
        ((day - timedelta(days=1)).date(), "a", 1, 15, Decimal(1), 0),
    ]
    assert store.spend_since(team.id, day.replace(hour=0)) == Decimal("0.75")
    assert store.spend_report(day, "search")[0].team == "search"
