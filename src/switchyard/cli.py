"""Command line: `switchyard serve` and `switchyard version`."""

import typer
import uvicorn

from switchyard import __version__

app = typer.Typer(add_completion=False, no_args_is_help=True)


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
