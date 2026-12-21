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


def test_limits(db: str) -> None:
    run("teams", "create", "search", "--rpm", "60")
    assert "rpm=60\ttpm=none" in run("teams", "list")
    run("teams", "set-limits", "search", "--tpm", "100000")
    assert "rpm=60\ttpm=100000" in run("teams", "list")  # rpm left alone
    run("teams", "set-limits", "search", "--rpm", "0")
    assert "rpm=none\ttpm=100000" in run("teams", "list")

    key = run("keys", "create", "search", "--rpm", "5", "--quiet").strip()
    prefix = key[:11]
    assert "rpm=5\ttpm=none" in run("keys", "list")
    run("keys", "set-limits", prefix, "--tpm", "500")
    assert "rpm=5\ttpm=500" in run("keys", "list")
    caller = KeyStore(db).authenticate(key)
    assert caller is not None
    assert (caller.team_rpm, caller.team_tpm, caller.key_rpm, caller.key_tpm) == (
        None,
        100000,
        5,
        500,
    )


def test_budgets_spend_and_prices(db: str) -> None:
    run("teams", "create", "search")
    out = run("teams", "set-budget", "search", "--daily", "50", "--monthly", "1000.5")
    assert "daily=$50.00 monthly=$1000.50" in out
    run("teams", "set-budget", "search", "--alert-percent", "80")
    listing = run("teams", "list")
    assert "daily=$50.00\tmonthly=$1000.50" in listing
    run("teams", "set-budget", "search", "--daily", "0")
    assert "daily=none" in run("teams", "list")
    for bad in ("lots", "-1", "0.001"):
        result = CliRunner().invoke(app, ["teams", "set-budget", "search", "--daily", bad])
        assert result.exit_code == 1

    assert "no usage" in run("spend")
    assert "fake-small\t1.00\t2.00" in run("prices")


def test_routes_lists_each_alias_and_its_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SWITCHYARD_ROUTES_FILE", str(Path(__file__).parent.parent / "examples/routes.toml")
    )
    result = CliRunner().invoke(app, ["routes"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "fast\tfake/fake-small",
        "smart\tfake/fake-large -> fake/fake-small",
    ]


def test_routes_fails_on_a_bad_target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "routes.toml"
    path.write_text('[aliases]\nfast = ["openai/gpt-4.1-mini"]\n')
    monkeypatch.setenv("SWITCHYARD_ROUTES_FILE", str(path))
    result = CliRunner().invoke(app, ["routes"])
    assert result.exit_code != 0
    assert "provider 'openai' is not configured" in result.output
