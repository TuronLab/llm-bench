from __future__ import annotations

import json
import shlex
import time
from collections import Counter
from pathlib import Path

import typer
import yaml
from pydantic import ValidationError
from rich.markup import escape
from rich.progress import BarColumn, Progress, TextColumn
from rich.table import Table

from apps.cli.client import client, console, error_console
from infrastructure.providers.launcher_templates import resolve_options
from infrastructure.providers.model_downloads import PRE_START_STRATEGIES, prepare_model
from infrastructure.storage.schemas import ExperimentDefinition

app = typer.Typer(no_args_is_help=True)


def _load_definition(path: Path) -> ExperimentDefinition:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return ExperimentDefinition.model_validate(raw)


FINISHED_STATUSES = ("completed", "failed", "cancelled")


def _print_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        console.print(f"[yellow]Warning:[/yellow] {escape(warning)}", soft_wrap=True)


def _print_unfinished(record: dict, rerun_command: str) -> None:
    """After a run: the warnings again (they scrolled away) and every job that did not complete,
    as plain lines that can be copied, with how to launch them again."""
    if record["status"] not in FINISHED_STATUSES:
        return
    _print_warnings(record.get("warnings", []))
    unfinished = [job for job in record["jobs"] if job["status"] != "completed"]
    if not unfinished:
        return
    console.print(f"[bold red]Did not complete ({len(unfinished)})[/bold red]")
    for job in unfinished:
        line = f"{job.get('provider_name') or ''} / {job['model']} / {job['benchmark']}: {job['status']}"
        if job.get("error"):
            line += f": {job['error']}"
        console.print(f"  {escape(line)}", soft_wrap=True)
    console.print(
        f"Fix the cause and run the experiment file again ({escape(rerun_command)}): items that "
        "already completed are skipped, so only these will run.",
        soft_wrap=True,
    )


@app.command("validate")
def validate(experiment_file: Path = typer.Argument(..., exists=True, help="Path to experiment YAML")):
    """Validate an experiment YAML file without submitting it."""
    try:
        definition = _load_definition(experiment_file)
    except ValidationError as exc:
        error_console.print(f"Invalid experiment file:\n{escape(str(exc))}")
        raise typer.Exit(code=1)
    servable = sum(
        1 for provider in definition.providers for model in definition.models
        if model.identifier_for(provider.key) is not None
    )
    load_levels = (
        len(definition.load_testing.modes) * len(definition.load_testing.concurrent_users)
        if definition.load_testing else 0
    )
    per_pair = len(definition.benchmarks) + load_levels
    console.print(
        f"[bold green]Valid.[/bold green] '{definition.name}' will run "
        f"{servable * per_pair} jobs ({servable} provider/model pairs x {per_pair} items: "
        f"{len(definition.benchmarks)} benchmarks and {load_levels} load-test levels) "
        f"in {definition.execution.mode.value} mode."
    )
    _print_warnings(definition.warnings())


def _load_for_download(path: Path) -> ExperimentDefinition | None:
    """The definition in ``path``, or None after saying why it cannot be read."""
    try:
        return _load_definition(path)
    except (ValidationError, yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        error_console.print(f"Invalid experiment file {escape(str(path))}:\n{escape(str(exc))}")
        return None


def _download_provider(provider, definition: ExperimentDefinition, seen: set) -> Counter:
    """Download what one provider's models need; the counts of ready, failed and left-to-the-server."""
    counts: Counter = Counter()
    template = provider.resolve_template()
    if template.kind == "external":
        return counts
    options_key = json.dumps(provider.options, sort_keys=True, default=str)  # two instances may pin different revisions
    wanted = []
    for model in definition.models:
        identifier = model.identifier_for(provider.key)
        key = (provider.key, identifier, options_key)
        if identifier is not None and key not in seen:
            seen.add(key)
            wanted.append(identifier)
    if not wanted or template.download not in (*PRE_START_STRATEGIES, "ollama", "command"):
        return counts
    try:
        options = resolve_options(template, provider.options)
    except ValueError as exc:  # a ${VAR} that is not set: the same for every model of this provider
        error_console.print(f"[red]Failed[/red] {escape(provider.key)}: {escape(str(exc))} "
                            "(download reads variables from this shell, not from the API)", soft_wrap=True)
        counts["failed"] += 1
        return counts
    for identifier in wanted:
        outcome = _download_model(provider.key, template, identifier, options)
        counts[outcome] += 1
    return counts


def _download_model(launcher: str, template, identifier: str, options: dict) -> str:
    """``ready``, ``failed`` or ``deferred`` (the server fetches it when it starts), after saying which."""
    name = f"{escape(launcher)}: {escape(identifier)}"
    if template.download in ("ollama", "command"):
        console.print(f"[dim]{name} downloads when the server starts[/dim]", soft_wrap=True)
        return "deferred"
    try:
        prepared = prepare_model(template, identifier, options)
    except Exception as exc:  # noqa: BLE001 - one failed model must not stop the others
        error_console.print(f"[red]Failed[/red] {name}: {escape(str(exc))}", soft_wrap=True)
        return "failed"
    if not (prepared.model_path or prepared.snapshot_dir):
        console.print(f"[dim]{name}: nothing to fetch now, the server resolves it when it starts[/dim]",
                      soft_wrap=True)
        return "deferred"
    console.print(f"[green]Ready[/green] {name}", soft_wrap=True)
    return "ready"


@app.command("download")
def download(experiment_files: list[Path] = typer.Argument(..., exists=True, help="Experiment YAML files")):
    """Download the models of experiment files, in the order the files are given, without running anything.

    The files go where a run would put them (BENCHLAB_MODELS_DIR), so the run that follows
    finds them. A model needed by several files, or by several of them under one launcher with
    the same options, is fetched once. Models that Ollama and similar servers download once
    they are up, and ids the server resolves itself, are left for the run. ${VAR} references in
    options are read from this shell.
    """
    totals: Counter = Counter()
    seen: set = set()
    for path in experiment_files:
        definition = _load_for_download(path)
        if definition is None:
            totals["invalid"] += 1
            continue
        _print_warnings(definition.warnings())
        for provider in definition.providers:
            totals.update(_download_provider(provider, definition, seen))
    if not totals:
        console.print("Nothing to download ahead of the run: no launcher in these experiments fetches "
                      "models beforehand (or no model has a launcher to serve it).")
        return
    console.print(f"{totals['ready']} ready, {totals['failed']} failed, "
                  f"{totals['deferred']} left for when the server starts.")
    if totals["failed"] or totals["invalid"]:
        raise typer.Exit(code=1)


@app.command("create")
def create(
    experiment_file: Path = typer.Argument(
        None, help="Path to experiment YAML. Omit to launch the interactive wizard."
    )
):
    """Submit an experiment definition to the API service (does not start execution)."""
    if experiment_file is None:
        definition = _interactive_wizard()
    else:
        definition = _load_definition(experiment_file)
    record = client.post("/experiments", json=definition.model_dump(mode="json"))
    console.print(f"Created experiment [bold cyan]{record['id']}[/bold cyan] ('{definition.name}')")
    _print_warnings(record.get("warnings", []))
    console.print("Run it with: [bold]llm-bench experiment run " + record["id"] + "[/bold]")


def _interactive_wizard() -> ExperimentDefinition:
    """Prompt-driven creation of a benchmark experiment (launcher, models, benchmarks, execution mode).

    Load testing needs a YAML file or the web wizard.
    """
    from infrastructure.storage.schemas import ExecutionConfig, ExecutionMode, ProviderSpec

    console.print("[bold]Experiment creation wizard[/bold]")
    name = typer.prompt("Experiment name")

    providers_data = client.get("/providers")
    launcher_template = typer.prompt(
        f"Launcher template [{', '.join(providers_data['types'])}]",
        default=providers_data["types"][0],
    )
    options = {}
    for field in providers_data["schemas"].get(launcher_template, []):
        default = field.get("default")
        value = typer.prompt(field["label"], default=str(default) if default is not None else "")
        if value and value != str(default):  # unchanged defaults stay the template's
            options[field["key"]] = _coerce_option(value, field.get("type"))

    models = [m.strip() for m in typer.prompt("Models (comma-separated)").split(",") if m.strip()]
    benchmarks = [b.strip() for b in typer.prompt("Benchmarks (comma-separated)").split(",") if b.strip()]

    mode = typer.prompt("Execution mode [sequential/parallel]", default="sequential")
    workers = 1
    if mode == "parallel":
        workers = int(typer.prompt("Number of workers", default="2"))

    return ExperimentDefinition(
        name=name,
        providers=[ProviderSpec(launcher_template=launcher_template, options=options)],
        models=models,
        benchmarks=benchmarks,
        execution=ExecutionConfig(mode=ExecutionMode(mode), workers=workers),
    )


def _coerce_option(value: str, field_type: str | None):
    """Turn a wizard answer into the type the launcher option declares."""
    try:
        if field_type == "integer":
            return int(value)
        if field_type == "number":
            return float(value)
    except ValueError:
        return value
    if field_type == "boolean":
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return value


@app.command("run")
def run(
    experiment: str = typer.Argument(..., help="Experiment YAML path OR an existing experiment ID"),
    watch: bool = typer.Option(True, help="Stream progress until completion"),
    overwrite: bool = typer.Option(False, help="Re-run equivalent benchmark/load-test items"),
):
    """Create (if given a file) and run an experiment, optionally streaming progress."""
    experiment_id = experiment
    path = Path(experiment)
    if path.exists():
        definition = _load_definition(path)
        record = client.post("/experiments", params={"overwrite": overwrite}, json=definition.model_dump(mode="json"))
        experiment_id = record["id"]
        warnings = record.get("warnings", [])
        console.print(f"Created experiment [bold cyan]{experiment_id}[/bold cyan]")
        _print_warnings(warnings)
        for item in record.get("skipped_items", []):
            label = item["benchmark"] or f"{item['load_testing_mode']} / {item['concurrent_users']} users"
            detail = item["existing_experiment"]
            console.print(
                f"[yellow]Skipped[/yellow] {escape(item['provider'])} / {escape(item['model'])} / {escape(label)}: "
                f"an equivalent item already completed or is running in {item['existing_experiment_id']}\n"
                f"Configuration:\n{escape(json.dumps(detail, indent=2, ensure_ascii=False))}"
            )
            import logging
            logging.getLogger("benchlab.cli.experiments").info(
                "Skipped equivalent item provider=%s model=%s item=%s existing_experiment=%s details=%s",
                item["provider"], item["model"], label, item["existing_experiment_id"], detail)
        if not record["jobs"]:
            skipped = record.get("skipped_items", [])
            reasons = []
            if skipped:
                reasons.append(f"{len(skipped)} item(s) already completed or are running in earlier experiments "
                               "(--overwrite runs them again)")
            if warnings:
                reasons.append("some models are skipped, see the warnings above")
            console.print(f"[yellow]Nothing to run:[/yellow] "
                          f"{'; '.join(reasons) or 'the file defines no benchmarks or load test'}.")
            raise typer.Exit(code=0 if skipped else 1)

    client.post(f"/experiments/{experiment_id}/run")
    console.print(f"Started experiment [bold cyan]{experiment_id}[/bold cyan]")

    if watch:
        _watch_experiment(experiment_id, f"llm-bench experiment run {shlex.quote(str(path))}" if path.exists()
                          else "llm-bench experiment run <experiment file>")


def _watch_experiment(experiment_id: str, rerun_command: str) -> None:
    started_at = time.monotonic()
    last_preparation_notice = -15.0
    previous_statuses: dict[str, str] = {}
    console.print(
        "[dim]Preparing the provider and configured models. This can take several "
        "minutes on the first run while images or models download.[/dim]"
    )
    console.print(
        "[dim]Detailed logs: the terminal where the API (uvicorn) is running.[/dim]"
    )
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total} jobs"),
        console=console,
    ) as progress:
        task_id = progress.add_task("Running experiment", total=1)
        while True:
            record = client.get(f"/experiments/{experiment_id}")
            jobs = record["jobs"]
            total = len(jobs) or 1
            done = sum(1 for j in jobs if j["status"] in ("completed", "failed", "cancelled"))
            progress.update(task_id, total=total, completed=done)

            pending = sum(1 for j in jobs if j["status"] == "pending")
            elapsed = int(time.monotonic() - started_at)
            if pending == total and elapsed - last_preparation_notice >= 15:
                console.print(
                    "[dim]Still preparing provider/models "
                    f"({elapsed}s elapsed; {pending}/{total} jobs pending).[/dim]"
                )
                last_preparation_notice = elapsed

            for job in jobs:
                old_status = previous_statuses.get(job["id"])
                new_status = job["status"]
                if old_status is not None and old_status != new_status:
                    console.print(
                        f"[cyan]{escape(job['model'])}[/cyan] / {escape(job['benchmark'])}: "
                        f"[bold]{new_status}[/bold]"
                    )
                previous_statuses[job["id"]] = new_status
            if record["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(3)
    console.print(f"Experiment finished with status: [bold]{record['status']}[/bold]")
    _print_job_table(record["jobs"])
    _print_unfinished(record, rerun_command)


def _print_job_table(jobs: list[dict]) -> None:
    table = Table(title="Jobs")
    table.add_column("Provider")
    table.add_column("Model")
    table.add_column("Benchmark")
    table.add_column("Status")
    table.add_column("Error")
    for job in jobs:
        style = {
            "completed": "green",
            "failed": "red",
            "running": "yellow",
        }.get(job["status"], "white")
        table.add_row(
            escape(job.get("provider_name") or ""), escape(job["model"]), escape(job["benchmark"]),
            f"[{style}]{job['status']}[/{style}]", escape(job.get("error") or ""),
        )
    console.print(table)


@app.command("status")
def status(experiment_id: str = typer.Argument(...)):
    """Show current status and job breakdown for an experiment."""
    record = client.get(f"/experiments/{experiment_id}")
    console.print(f"Experiment: [bold]{escape(record['definition']['name'])}[/bold] ({record['status']})")
    _print_job_table(record["jobs"])
    _print_unfinished(record, "llm-bench experiment run <experiment file>")


@app.command("logs")
def logs(
    experiment_id: str = typer.Argument(...),
    job_id: str = typer.Argument(...),
    tail: int = typer.Option(200, help="Number of lines to show"),
):
    """Show execution logs for a specific job within an experiment."""
    data = client.get(f"/experiments/{experiment_id}/logs/{job_id}", params={"tail": tail})
    for line in data["lines"]:
        console.print(line)


@app.command("cancel")
def cancel(experiment_id: str = typer.Argument(...)):
    """Cancel a running experiment."""
    client.post(f"/experiments/{experiment_id}/cancel")
    console.print(f"[bold yellow]Cancellation requested[/bold yellow] for {experiment_id}")


@app.command("list")
def list_experiments():
    """List all known experiments."""
    data = client.get("/experiments")
    table = Table(title="Experiments")
    table.add_column("ID")
    table.add_column("Name")
    table.add_column("Status")
    table.add_column("Jobs")
    for exp in data["experiments"]:
        table.add_row(exp["id"], exp["name"], exp["status"], str(exp["total_jobs"]))
    console.print(table)
