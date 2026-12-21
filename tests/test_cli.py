from pathlib import Path

import pytest
from typer.testing import CliRunner

from switchyard.cli import app
from switchyard.keys import KeyStore


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite:///{tmp_path / 'cli.db'}"
    monkeypatch.setenv("SWITCHYARD_DATABASE_URL", url)
    return url


def run(*args: str) -> str:
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_teams_and_keys_round_trip(db: str) -> None:
    run("teams", "create", "search", "--models", "fake-small, fake-large")
    assert "search\tmodels=fake-small,fake-large" in run("teams", "list")

    key = run("keys", "create", "search", "--name", "citewise", "--quiet").strip()
    assert key.startswith("sy-")
    caller = KeyStore(db).authenticate(key)
    assert caller is not None and caller.team == "search"

    listing = run("keys", "list")
    prefix = listing.split("\t")[0]
    assert key.startswith(prefix) and key not in listing
    assert "name=citewise\tactive" in listing

    run("keys", "revoke", prefix)
    assert "revoked" in run("keys", "list", "--team", "search")
    assert KeyStore(db).authenticate(key) is None

    run("teams", "set-models", "search", "--all")
    assert "models=all" in run("teams", "list")


def test_errors_exit_non_zero(db: str) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["keys", "create", "nobody"]).exit_code == 1
    assert runner.invoke(app, ["keys", "revoke", "sy-nothing"]).exit_code == 1
    run("teams", "create", "a")
    assert runner.invoke(app, ["teams", "create", "a"]).exit_code == 1
    assert runner.invoke(app, ["teams", "set-models", "a"]).exit_code == 1
