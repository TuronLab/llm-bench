from __future__ import annotations

import typer
from rich.table import Table

from apps.cli.client import client, console

app = typer.Typer(no_args_is_help=True)


def _where_it_runs(summary: dict) -> str:
    if summary.get("kind") == "external":
        return "already running"
    if summary.get("kind") == "harness":
        return "in-process"
    return "docker" if summary.get("runs_in_docker") else "local"


@app.command("list")
def list_providers():
    """List the launcher templates, where they run and their configuration options."""
    data = client.get("/providers")
    table = Table(title="Launcher templates (use as `launcher_template`)")
    table.add_column("Name", style="cyan")
    table.add_column("Runs", style="white")
    table.add_column("Needs on PATH", style="white")
    table.add_column("Options", style="white")
    for name in data["types"]:
        summary = data.get("templates", {}).get(name, {})
        fields = data["schemas"].get(name, [])
        table.add_row(
            name,
            _where_it_runs(summary),
            ", ".join(summary.get("requires", [])),
            ", ".join(f["key"] for f in fields),
        )
    console.print(table)
