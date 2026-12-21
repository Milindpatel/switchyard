"""The schema upgrades in place, including databases made before migrations existed."""

import os
from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from switchyard.db import make_engine, migrate, reset
from switchyard.keys import KeyStore


@pytest.fixture(
    params=["sqlite"] + (["postgres"] if os.environ.get("SWITCHYARD_TEST_DATABASE_URL") else [])
)
def url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'm.db'}"
    url = os.environ["SWITCHYARD_TEST_DATABASE_URL"]
    engine = make_engine(url)
    reset(engine)
    engine.dispose()
    return url


def version(url: str) -> str:
    engine = make_engine(url)
    with engine.connect() as c:
        value = c.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    engine.dispose()
    return str(value)


def test_a_new_database_is_at_the_latest_revision(url: str) -> None:
    KeyStore(url).engine.dispose()
    assert version(url) == "0003"


def test_a_milestone_3_database_is_upgraded_with_its_keys(url: str) -> None:
    # Build the milestone 3 schema, add a key, then forget Alembic was ever there: that is
    # what a database made by milestone 3's create_all looks like.
    engine = make_engine(url)
    migrate(engine, "0001")
    with engine.begin() as c:
        c.execute(text("DROP TABLE alembic_version"))
    engine.dispose()

    # Insert through raw SQL in the old shape, since today's models have more columns.
    engine = make_engine(url)
    with engine.begin() as c:
        c.execute(text("INSERT INTO teams (name, created_at) VALUES ('legacy', CURRENT_TIMESTAMP)"))
        team_id = c.execute(text("SELECT id FROM teams")).scalar_one()
        c.execute(
            text(
                "INSERT INTO api_keys (team_id, name, prefix, key_hash, created_at) "
                "VALUES (:t, '', 'sy-old00000', :h, CURRENT_TIMESTAMP)"
            ),
            {"t": team_id, "h": "0" * 64},
        )
    engine.dispose()

    store = KeyStore(url)
    assert version(url) == "0003"
    columns = {c["name"] for c in inspect(store.engine).get_columns("teams")}
    assert {"rpm", "tpm"} <= columns
    team = store.get_team("legacy")
    assert (team.rpm, team.tpm) == (None, None)
    assert store.get_key("sy-old00000").team_id == team.id
    store.engine.dispose()


def test_migrating_twice_changes_nothing(url: str) -> None:
    KeyStore(url).engine.dispose()
    KeyStore(url).engine.dispose()
    assert version(url) == "0003"
