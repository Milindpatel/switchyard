"""Command line: run the gateway, and manage teams and gateway keys."""

from datetime import timedelta
from typing import NoReturn

import typer
import uvicorn

from switchyard import __version__
from switchyard.config import Settings
from switchyard.keys import KeyStore, NotFound

app = typer.Typer(add_completion=False, no_args_is_help=True)
teams = typer.Typer(no_args_is_help=True, help="Create and list teams.")
keys = typer.Typer(no_args_is_help=True, help="Create, list and revoke gateway keys.")
app.add_typer(teams, name="teams")
app.add_typer(keys, name="keys")


def store() -> KeyStore:
    return KeyStore(Settings().database_url)


def model_list(models: str | None) -> list[str] | None:
    """'a,b' -> ['a', 'b']; nothing -> None, which means every model."""
    if models is None:
        return None
    return [m.strip() for m in models.split(",") if m.strip()]


def limit(value: int | None, current: int | None) -> int | None:
    """CLI limit options: left out keeps the current value, 0 removes the limit."""
    if value is None:
        return current
    return None if value == 0 else value


def show(value: int | None) -> str:
    return "none" if value is None else str(value)


RPM = typer.Option(None, min=0, help="Requests per minute. 0 removes the limit.")
TPM = typer.Option(None, min=0, help="Tokens per minute. 0 removes the limit.")


def fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Address to listen on."),
    port: int = typer.Option(8000, help="Port to listen on."),
) -> None:
    """Run the gateway."""
    uvicorn.run("switchyard.app:create_app", factory=True, host=host, port=port)


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@teams.command("create")
def teams_create(
    name: str,
    models: str | None = typer.Option(
        None, help="Comma-separated models the team may use. Leave out for every model."
    ),
    rpm: int | None = RPM,
    tpm: int | None = TPM,
) -> None:
    try:
        team = store().create_team(
            name, model_list(models), rpm=limit(rpm, None), tpm=limit(tpm, None)
        )
    except ValueError as exc:
        fail(str(exc))
    typer.echo(f"created team {team.name}")


@teams.command("set-models")
def teams_set_models(
    name: str,
    models: str | None = typer.Option(None, help="Comma-separated models."),
    all_models: bool = typer.Option(False, "--all", help="Allow every model."),
) -> None:
    if (models is None) == (not all_models):
        fail("pass either --models or --all")
    try:
        store().set_team_models(name, None if all_models else model_list(models))
    except NotFound as exc:
        fail(str(exc))
    typer.echo(f"updated team {name}")


@teams.command("set-limits")
def teams_set_limits(name: str, rpm: int | None = RPM, tpm: int | None = TPM) -> None:
    """Change a team's per-minute limits. Options left out stay as they are."""
    keys_ = store()
    try:
        team = keys_.get_team(name)
        team = keys_.set_team_limits(name, rpm=limit(rpm, team.rpm), tpm=limit(tpm, team.tpm))
    except NotFound as exc:
        fail(str(exc))
    typer.echo(f"team {name}: rpm={show(team.rpm)} tpm={show(team.tpm)}")


@teams.command("list")
def teams_list() -> None:
    for team in store().list_teams():
        allowed = ",".join(team.allowed_models) if team.allowed_models is not None else "all"
        typer.echo(f"{team.name}\tmodels={allowed}\trpm={show(team.rpm)}\ttpm={show(team.tpm)}")


@keys.command("create")
def keys_create(
    team: str,
    name: str = typer.Option("", help="A label, such as the app that will use the key."),
    models: str | None = typer.Option(
        None, help="Comma-separated models, narrower than the team's. Leave out for the team's."
    ),
    expires_days: int | None = typer.Option(None, min=1, help="Days until the key stops working."),
    rpm: int | None = RPM,
    tpm: int | None = TPM,
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Print only the key."),
) -> None:
    """Create a key. It is printed once and cannot be shown again."""
    expires = timedelta(days=expires_days) if expires_days else None
    try:
        raw, record = store().create_key(
            team,
            name=name,
            models=model_list(models),
            expires_in=expires,
            rpm=limit(rpm, None),
            tpm=limit(tpm, None),
        )
    except NotFound as exc:
        fail(str(exc))
    if quiet:
        typer.echo(raw)
        return
    typer.echo(f"key for team {team} (prefix {record.prefix}). It will not be shown again:")
    typer.echo(raw)


@keys.command("list")
def keys_list(team: str | None = typer.Option(None, help="Only this team's keys.")) -> None:
    try:
        records = store().list_keys(team)
    except NotFound as exc:
        fail(str(exc))
    for k in records:
        state = "revoked" if k.revoked_at else "active"
        expires = k.expires_at.date().isoformat() if k.expires_at else "never"
        used = k.last_used_at.isoformat(timespec="seconds") if k.last_used_at else "never"
        typer.echo(
            f"{k.prefix}\tteam={k.team.name}\tname={k.name or '-'}\t{state}"
            f"\texpires={expires}\tlast_used={used}\trpm={show(k.rpm)}\ttpm={show(k.tpm)}"
        )


@keys.command("set-limits")
def keys_set_limits(prefix: str, rpm: int | None = RPM, tpm: int | None = TPM) -> None:
    """Change one key's per-minute limits, on top of its team's."""
    keys_ = store()
    try:
        record = keys_.get_key(prefix)
        record = keys_.set_key_limits(
            prefix, rpm=limit(rpm, record.rpm), tpm=limit(tpm, record.tpm)
        )
    except NotFound as exc:
        fail(str(exc))
    typer.echo(f"key {prefix}: rpm={show(record.rpm)} tpm={show(record.tpm)}")


@keys.command("revoke")
def keys_revoke(prefix: str) -> None:
    """Revoke a key by the prefix that `keys list` shows. It stops working at once."""
    try:
        store().revoke(prefix)
    except NotFound as exc:
        fail(str(exc))
    typer.echo(f"revoked {prefix}")
