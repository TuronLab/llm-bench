from __future__ import annotations

from typing import Optional

import typer
from rich.table import Table

from apps.cli.client import client, console

app = typer.Typer(no_args_is_help=True)


@app.command("list")
def list_models(
    provider: str = typer.Option(
        ..., "--provider", "-p",
        help="Launcher template of an endpoint that is already running, e.g. 'openai_compatible'",
    ),
    endpoint: Optional[str] = typer.Option(None, help="Endpoint URL, e.g. http://localhost:8080/v1"),
    api_key: Optional[str] = typer.Option(
        None, "--api-key",
        help="Key the endpoint asks for. Pass '${OPENAI_API_KEY}' (in single quotes) to have the API "
        "read it from its own environment instead of typing it on the command line.",
    ),
):
    """List the models an already-running OpenAI-compatible endpoint serves.

    Servers that a launcher starts have nothing to list until an experiment runs:
    their models come from the experiment's catalogue.
    """
    options = {key: value for key, value in {"endpoint": endpoint, "api_key": api_key}.items() if value is not None}
    data = client.post(f"/providers/{provider}/models", json=options)
    table = Table(title=f"Models available via {provider}")
    table.add_column("Model ID", style="cyan")
    for model in data.get("models", []):
        table.add_row(model.get("id", "?"))
    console.print(table)
