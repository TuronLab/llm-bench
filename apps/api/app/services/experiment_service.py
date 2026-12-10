"""
Experiment orchestration service.

This is where the end-to-end workflow described in the project spec is
implemented:

    1. Download the models each launcher needs (shared models directory).
    2. Start the server by running its launcher command on this machine.
    3. Wait until it answers the OpenAI-compatible API.
    4. Execute the benchmarks / load tests for every (model, benchmark) pair.
    5. Store the results.
    6. Stop the server and continue.

Fault isolation
----------------
A single broken model or benchmark must never take down the rest of the
experiment. Three layers enforce this:

  * Job-level: the `Scheduler` already wraps every individual (model,
    benchmark) job in a try/except -- a job that raises is marked FAILED and
    the scheduler moves on to the next job (see core/scheduler/scheduler.py).

  * Model-level: servers that serve one model per process (vLLM, llama.cpp,
    oMLX, ...) are started and stopped *per model*. If a download or the
    launch for model X fails (bad checkpoint, OOM, port conflict, ...), only
    model X's jobs are marked FAILED with the captured error; the loop
    continues to the next model with a clean server. Launchers that serve
    several models from one process (Ollama, OpenAI-compatible APIs) are
    started once and reused across all models.

  * Experiment-level: the entire run is additionally wrapped in a top-level
    try/except as a last-resort safety net, so an unexpected bug can never
    leave an experiment stuck in RUNNING forever -- it will always end up
    FAILED with a recorded error instead of silently dying in its thread.

The service builds `ScheduledJob`s from an `ExperimentDefinition` and hands
them to the `Scheduler`, which enforces sequential/parallel semantics and
per-provider concurrency safety. Job and experiment status transitions are
persisted immediately so the live monitoring page (which polls the REST
API) and API service restarts both see consistent state.

A model in the experiment is a catalogue entry: results always carry its
logical name, while each launcher is told its own identifier for it (a
Hugging Face id for vLLM, a GGUF reference for llama.cpp, a tag for Ollama).
A launcher with no identifier for a model has no jobs for it.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Optional

from core.runner.harness_runner import LOGS_DIR, run_benchmark
from core.runner.load_testing_runner import run_load_testing_test
from core.scheduler.job import ScheduledJob
from core.scheduler.scheduler import Scheduler
from infrastructure.providers.base import Provider, ProviderConfig
from infrastructure.providers.launcher_templates import resolve_options
from infrastructure.providers.model_downloads import PreparedModel, prepare_model
from infrastructure.providers.option_env import referenced_values
from infrastructure.providers.registry import create_provider
from infrastructure.storage.experiment_store import experiment_store
from infrastructure.storage.load_testing_store import load_testing_store
from infrastructure.storage.result_store import result_store
from infrastructure.serving import environment_problems, forbidden_load_test_flags
from infrastructure.storage.schemas import (
    ExperimentDefinition,
    ExperimentRecord,
    ExperimentStatus,
    JobRecord,
    JobStatus,
    ModelSpec,
    ProviderSpec,
)

logger = logging.getLogger("benchlab.services.experiments")

# Tracks the in-memory Scheduler for each currently-running experiment so
# `cancel_experiment` can signal it. Experiment *history* still lives on
# disk via `experiment_store`; this is purely a runtime index.
_active_schedulers: dict[str, Scheduler] = {}
_active_lock = threading.Lock()

# (provider instance name, model name) -> what the launcher needs to serve it.
_Prepared = dict[tuple[str, str], PreparedModel]


def _serves_one_model_per_process(spec: ProviderSpec) -> bool:
    """True for launchers that must be restarted for every model they serve."""
    template = spec.resolve_template()
    return template.kind == "server" and not template.multi_model


def _model_named(definition: ExperimentDefinition, name: str) -> ModelSpec:
    return next(model for model in definition.models if model.name == name)


def _identifier(definition: ExperimentDefinition, spec: ProviderSpec, model_name: str) -> str:
    """What ``spec``'s launcher is told to serve for the model called ``model_name``."""
    identifier = _model_named(definition, model_name).identifier_for(spec.key)
    if identifier is None:  # Jobs are only created for models the launcher can serve.
        raise RuntimeError(f"'{spec.key}' has no identifier for model '{model_name}'")
    return identifier


def recover_interrupted_experiments() -> int:
    """Mark persisted executions as failed after an unexpected process stop."""
    recovered = 0
    for record in experiment_store.list_all():
        if record.status not in (ExperimentStatus.QUEUED, ExperimentStatus.RUNNING):
            continue
        for job in record.jobs:
            if job.status in (JobStatus.PENDING, JobStatus.STARTING_PROVIDER, JobStatus.RUNNING):
                job.status = JobStatus.FAILED
                job.error = "Execution interrupted because the API process stopped unexpectedly."
                job.finished_at = datetime.utcnow()
        record.status = ExperimentStatus.FAILED
        record.updated_at = datetime.utcnow()
        experiment_store.save(record)
        recovered += 1
        logger.warning("Recovered interrupted experiment %s as failed", record.id)
    return recovered


def _item_signature(
    definition: ExperimentDefinition,
    provider_name: str,
    model: str,
    benchmark: str | None = None,
    concurrent_users: int | None = None,
    load_testing_mode: str | None = None,
) -> dict[str, Any]:
    """Canonical execution signature for one benchmark/load-test item."""
    data = definition.model_dump(mode="json", exclude={"name", "description", "benchmarks"})
    data["providers"] = [
        p for p in data["providers"] if (p.get("name") or p.get("launcher_template")) == provider_name
    ]
    # What this provider is told to serve, not the whole catalogue entry: serving the model through
    # another identifier is a different measurement, but another launcher's entry is not.
    provider = next(spec for spec in definition.providers if spec.instance_name == provider_name)
    data["models"] = [{"name": model, "identifier": _model_named(definition, model).identifier_for(provider.key)}]
    if data.get("load_testing") is not None:
        data["load_testing"] = dict(data["load_testing"])
        data["load_testing"].pop("concurrent_users", None)
        data["load_testing"]["modes"] = [
            mode for mode in data["load_testing"].get("modes", []) if mode["name"] == load_testing_mode
        ]
        data["load_testing"]["_item_concurrent_users"] = concurrent_users
    data["_item"] = {
        "benchmark": benchmark,
        "concurrent_users": concurrent_users,
        "load_testing_mode": load_testing_mode,
    }
    return data


def _servable_pairs(definition: ExperimentDefinition) -> list[tuple[str, str]]:
    """(provider instance, model name) for every model the provider's launcher can serve."""
    return [
        (provider.instance_name, model.name)
        for provider in definition.providers
        for model in definition.models
        if model.identifier_for(provider.key) is not None
    ]


_IN_PROGRESS_JOBS = (JobStatus.PENDING, JobStatus.STARTING_PROVIDER, JobStatus.RUNNING)


def _is_settled(record: ExperimentRecord, job: JobRecord) -> bool:
    """A completed job, or one that an experiment which is running right now is going to run."""
    if job.status == JobStatus.COMPLETED:
        return True
    return record.status in (ExperimentStatus.QUEUED, ExperimentStatus.RUNNING) and job.status in _IN_PROGRESS_JOBS


def _existing_item_signatures() -> dict[tuple[Any, ...], list[ExperimentRecord]]:
    """Experiments that already hold each item, per item. A failed, cancelled or never-run item does
    not count, so running the same file again runs exactly what is still missing; one that is running
    right now does count, so it is not started twice."""
    matches: dict[tuple[Any, ...], list[ExperimentRecord]] = {}
    for record in experiment_store.list_all():
        definition = record.definition
        done = {(job.provider_name, job.model, job.benchmark) for job in record.jobs if _is_settled(record, job)}
        for provider_name, model in _servable_pairs(definition):
            for benchmark in definition.benchmarks:
                if (provider_name, model, benchmark) in done:
                    matches.setdefault(("benchmark", provider_name, model, benchmark), []).append(record)
            if definition.load_testing:
                for mode in definition.load_testing.modes:
                    for users in definition.load_testing.concurrent_users:
                        if (provider_name, model, _load_testing_job_name(mode.name, users)) in done:
                            key = ("load_testing", provider_name, model, mode.name, users)
                            matches.setdefault(key, []).append(record)
    return matches


def _same_item(definition: ExperimentDefinition, other: ExperimentDefinition, provider_name: str,
               model: str, **item: Any) -> bool:
    """Whether ``other`` already ran this exact item with the same configuration."""
    return _item_signature(definition, provider_name, model, **item) == _item_signature(
        other, provider_name, model, **item
    )


def create_experiment(definition: ExperimentDefinition, overwrite: bool = False) -> ExperimentRecord:
    existing = _existing_item_signatures() if not overwrite else {}
    pairs = _servable_pairs(definition)
    skipped: list[dict[str, Any]] = []
    jobs: list[JobRecord] = []
    warnings = definition.warnings()
    for warning in warnings:
        logger.warning("Experiment '%s': %s", definition.name, warning)

    def holder(key: tuple[Any, ...], **item: Any) -> ExperimentRecord | None:
        """An experiment that already holds this exact item (same configuration), if any."""
        return next((old for old in existing.get(key, [])
                     if _same_item(definition, old.definition, key[1], key[2], **item)), None)

    for provider_name, model in pairs:
        for benchmark in definition.benchmarks:
            old = holder(("benchmark", provider_name, model, benchmark), benchmark=benchmark)
            if old is not None:
                skipped.append(_skipped_item("benchmark", provider_name, model, old, benchmark=benchmark))
                continue
            jobs.append(JobRecord(experiment_id="", provider_name=provider_name, model=model,
                                  benchmark=benchmark))
        if not definition.load_testing:
            continue
        for mode in definition.load_testing.modes:
            for users in definition.load_testing.concurrent_users:
                key = ("load_testing", provider_name, model, mode.name, users)
                item = {"concurrent_users": users, "load_testing_mode": mode.name}
                old = holder(key, **item)
                if old is not None:
                    skipped.append(_skipped_item("load_testing", provider_name, model, old, **item))
                    continue
                jobs.append(JobRecord(
                    experiment_id="", provider_name=provider_name, model=model,
                    benchmark=_load_testing_job_name(mode.name, users), kind="load_testing",
                ))
    record = ExperimentRecord(definition=definition, status=ExperimentStatus.DRAFT, jobs=jobs)
    # Keep the information in the API response without changing the persisted schema.
    record.__dict__["skipped_items"] = skipped
    for job in record.jobs:
        job.experiment_id = record.id
    experiment_store.save(record)
    logger.info(
        "Created experiment %s (%s) with %d jobs; skipped %d equivalent items",
        record.id,
        definition.name,
        len(jobs),
        len(skipped),
    )
    return record


def _skipped_item(kind: str, provider_name: str, model: str, old: ExperimentRecord, *,
                  benchmark: str | None = None, concurrent_users: int | None = None,
                  load_testing_mode: str | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "provider": provider_name,
        "model": model,
        "benchmark": benchmark,
        "concurrent_users": concurrent_users,
        "load_testing_mode": load_testing_mode,
        "existing_experiment_id": old.id,
        "existing_experiment": old.definition.model_dump(mode="json"),
    }


def get_experiment(experiment_id: str) -> Optional[ExperimentRecord]:
    return experiment_store.get(experiment_id)


def list_experiments() -> list[ExperimentRecord]:
    return experiment_store.list_all()


def cancel_experiment(experiment_id: str) -> bool:
    with _active_lock:
        scheduler = _active_schedulers.get(experiment_id)
    if scheduler:
        scheduler.cancel()
    record = experiment_store.get(experiment_id)
    if record and record.status in (ExperimentStatus.RUNNING, ExperimentStatus.QUEUED):
        record.status = ExperimentStatus.CANCELLED
        record.updated_at = datetime.utcnow()
        experiment_store.save(record)
        return True
    return False


def run_experiment_background(experiment_id: str) -> None:
    """Kick off experiment execution on a background thread and return immediately."""
    thread = threading.Thread(target=_run_experiment_safe, args=(experiment_id,), daemon=True)
    thread.start()


def _run_experiment_safe(experiment_id: str) -> None:
    """
    Top-level safety net: whatever happens inside `_run_experiment`, this
    thread must never die silently and leave an experiment stuck in
    RUNNING. Anything unexpected that escapes the per-model handling below
    is caught here, logged, and reflected as a FAILED experiment status.
    """
    try:
        _run_experiment(experiment_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unexpected error running experiment %s", experiment_id)
        record = experiment_store.get(experiment_id)
        if record is not None and record.status != ExperimentStatus.CANCELLED:
            _fail_remaining_jobs(record, f"Unexpected orchestration error: {exc}")
    finally:
        with _active_lock:
            _active_schedulers.pop(experiment_id, None)


def _run_experiment(experiment_id: str) -> None:
    record = experiment_store.get(experiment_id)
    if record is None:
        logger.error("Cannot run unknown experiment %s", experiment_id)
        return

    record.status = ExperimentStatus.RUNNING
    record.started_at = datetime.utcnow()
    record.updated_at = datetime.utcnow()
    experiment_store.save(record)

    definition = record.definition
    _fail_providers_with_unusable_options(experiment_id, definition)
    prepared = _prepare_experiment_models(experiment_id, definition)
    for provider_spec in definition.providers:
        record = experiment_store.get(experiment_id)
        if record is None or record.status == ExperimentStatus.CANCELLED:
            _cancel_pending_jobs(experiment_id)
            return
        provider_name = provider_spec.instance_name
        if not any(job.provider_name == provider_name and job.status == JobStatus.PENDING for job in record.jobs):
            continue
        if _serves_one_model_per_process(provider_spec):
            _run_single_model_provider_experiment(
                experiment_id, record, definition, provider_name, provider_spec, prepared
            )
        else:
            _run_shared_provider_experiment(experiment_id, record, definition, provider_name, provider_spec)

    _finalize_experiment_status(experiment_id)


def option_problems(definition: ExperimentDefinition) -> list[str]:
    """One sentence per provider whose options cannot be turned into a launch.

    The usual cause is a ``${VAR}`` that is not set (or empty) in the API's environment.
    """
    load_testing = definition.load_testing is not None
    problems = list(environment_problems(load_testing=load_testing))
    for spec in definition.providers:
        problems.extend(f"Provider '{spec.instance_name}': {message}"
                        for message in _provider_problems(spec, load_testing))
    return problems


def _provider_problems(spec: ProviderSpec, load_testing: bool) -> list[str]:
    """Why this provider's server cannot be launched for the experiment, one message each.

    Its options are read from the environment, so a variable that was fine when the experiment
    was created can have changed since. In a load test, the resolved ``extra_args`` may not
    carry a flag that would put a cache or speculation back in.
    """
    try:
        options = _launch_options(spec)
    except ValueError as exc:
        return [str(exc)]
    if not load_testing:
        return []
    return [f"extra_args {message}" for message in forbidden_load_test_flags(options.get("extra_args", []))]


def _launch_options(spec: ProviderSpec) -> dict[str, Any]:
    """The options a provider's server is started with: ``${VAR}`` references read, values converted.

    Done at launch so a key kept in the environment is never written to the stored experiment.
    """
    return resolve_options(spec.resolve_template(), spec.options)


def _fail_providers_with_unusable_options(experiment_id: str, definition: ExperimentDefinition) -> None:
    """Fail, before anything is downloaded or started, the jobs of providers whose options cannot be used.

    The checks made when the experiment was created are repeated here, because the environment
    they read can have changed since: a load test never runs with a cache switched back on.
    """
    load_testing = definition.load_testing is not None
    shared = environment_problems(load_testing=load_testing)
    for spec in definition.providers:
        problems = [*shared, *_provider_problems(spec, load_testing)]
        if not problems:
            continue
        record = experiment_store.get(experiment_id)
        if record is None:
            return
        message = "; ".join(problems)
        logger.error("Provider %s of experiment %s cannot start: %s", spec.instance_name, experiment_id, message)
        models = list(dict.fromkeys(job.model for job in record.jobs if job.provider_name == spec.instance_name))
        _fail_jobs_for_models(record, models, message, only_pending=True, provider_name=spec.instance_name)


def _prepare_experiment_models(experiment_id: str, definition: ExperimentDefinition) -> _Prepared:
    """Finish the downloads that happen before a server starts, ahead of any benchmark request.

    A failed download fails only the jobs of that provider and model. Downloads
    that need the server up (Ollama, ...) happen when the server starts.
    """
    prepared: _Prepared = {}
    for spec in definition.providers:
        provider_name = spec.instance_name
        template = spec.resolve_template()
        if template.kind == "external":
            continue
        for model in definition.models:
            identifier = model.identifier_for(spec.key)
            record = experiment_store.get(experiment_id)
            if record is None or record.status == ExperimentStatus.CANCELLED:
                return prepared
            if identifier is None or not any(
                job.provider_name == provider_name and job.model == model.name
                and job.status == JobStatus.PENDING for job in record.jobs
            ):
                continue
            try:
                prepared[(provider_name, model.name)] = prepare_model(template, identifier, _launch_options(spec))
            except Exception as exc:  # noqa: BLE001 - isolate model download failures
                logger.error("Could not prepare model %s for %s: %s", model.name, provider_name, exc)
                _fail_jobs_for_models(record, [model.name], f"Model download failed: {exc}",
                                      only_pending=True, provider_name=provider_name)
    return prepared


def _run_shared_provider_experiment(
    experiment_id: str,
    record: ExperimentRecord,
    definition: ExperimentDefinition,
    provider_name: str,
    provider_spec: ProviderSpec,
) -> None:
    """One server, started once, serving every model of the experiment."""
    pending_models = list(dict.fromkeys(
        job.model for job in record.jobs
        if job.provider_name == provider_name and job.status == JobStatus.PENDING
    ))
    provider_config = _build_provider_config(provider_name, _launch_options(provider_spec), provider_spec)

    try:
        provider = create_provider(provider_config)
        _start_provider(provider)
    except Exception as exc:  # noqa: BLE001 - intentionally broad: any provider failure
        # (ProviderError, an httpx timeout, a bad config KeyError, ...) must
        # be isolated to this provider's jobs rather than propagate and abort
        # the whole experiment.
        logger.error("Provider failed to start for experiment %s: %s", experiment_id, exc)
        _fail_jobs_for_models(record, pending_models, str(exc), provider_name=provider_name)
        return

    try:
        # The cancel may have arrived while the server was starting or the
        # models were downloading: nothing may run on it, and it goes down below.
        record = _ensure_models(experiment_id, provider, provider_spec, definition, pending_models)
        if record is None or _is_cancelled(experiment_id):
            _cancel_pending_jobs(experiment_id, provider_name)
            return
        scheduler = _new_scheduler(experiment_id, definition)
        scheduled = [
            ScheduledJob(
                record=job,
                run=_make_job_runner(provider, job, definition,
                                     _identifier(definition, provider_spec, job.model)),
                provider_key=provider_name,
                supports_concurrency=provider_config.supports_concurrency,
            )
            for job in record.jobs
            if job.status == JobStatus.PENDING and job.provider_name == provider_name
        ]
        scheduler.run_all(scheduled)
    finally:
        _stop_provider(provider, provider_config)


def _ensure_models(
    experiment_id: str,
    provider: Provider,
    provider_spec: ProviderSpec,
    definition: ExperimentDefinition,
    model_names: list[str],
) -> Optional[ExperimentRecord]:
    """Make every model available on a running shared server.

    Returns the refreshed record, or None when the experiment was cancelled.
    A model that cannot be downloaded fails its own jobs and nothing else.
    """
    provider_name = provider_spec.instance_name
    for model_name in model_names:
        record = experiment_store.get(experiment_id)
        if record is None or record.status == ExperimentStatus.CANCELLED:
            return None
        try:
            provider.ensure_model(_identifier(definition, provider_spec, model_name))
        except Exception as exc:  # noqa: BLE001 - isolate model download failures
            logger.error("Could not prepare model %s for %s: %s", model_name, provider_name, exc)
            _fail_jobs_for_models(record, [model_name], f"Model download failed: {exc}",
                                  only_pending=True, provider_name=provider_name)
    return experiment_store.get(experiment_id)


def _run_single_model_provider_experiment(
    experiment_id: str,
    record: ExperimentRecord,
    definition: ExperimentDefinition,
    provider_name: str,
    provider_spec: ProviderSpec,
    prepared: _Prepared,
) -> None:
    """
    Servers that serve one model per process are cycled: start, run all
    benchmarks for that model, stop, move to the next model. A failure
    launching or running against one model's server is isolated to that
    model's jobs and does NOT stop the experiment.
    """
    for model in definition.models:
        record = experiment_store.get(experiment_id)  # refresh in case of concurrent cancel
        if record is None or record.status == ExperimentStatus.CANCELLED:
            logger.info("Experiment %s cancelled; stopping model loop", experiment_id)
            _cancel_pending_jobs(experiment_id, provider_name)
            return

        model_jobs = [
            j for j in record.jobs
            if j.model == model.name and j.provider_name == provider_name and j.status == JobStatus.PENDING
        ]
        if not model_jobs:
            continue

        identifier = _identifier(definition, provider_spec, model.name)
        options = {**_launch_options(provider_spec), "model": identifier}
        provider_config = _build_provider_config(provider_name, options, provider_spec)

        try:
            provider = create_provider(provider_config)
            ready = prepared.get((provider_name, model.name))
            if ready is not None:
                provider.use_prepared(ready)
            _start_provider(provider)
        except Exception as exc:  # noqa: BLE001 - intentionally broad: any provider failure
            # (ProviderError, an httpx timeout, a bad config KeyError, an OOM
            # signal surfaced as a generic RuntimeError, ...) must be isolated
            # to THIS model's jobs only. Narrowing this catch to specific
            # exception types would let an unanticipated failure mode escape
            # to the top-level safety net, which fails every remaining job in
            # the experiment -- exactly what per-model isolation exists to
            # prevent.
            logger.error(
                "Provider failed to start for model '%s' in experiment %s: %s. "
                "Skipping this model and continuing with the rest.",
                model.name,
                experiment_id,
                exc,
            )
            _fail_jobs_for_models(record, [model.name], str(exc), provider_name=provider_name)
            continue  # <-- the key behavior: move on to the next model

        if _is_cancelled(experiment_id):
            # Cancelled while this server was starting: do not benchmark it.
            _stop_provider(provider, provider_config)
            _cancel_pending_jobs(experiment_id, provider_name)
            return

        scheduler = _new_scheduler(experiment_id, definition)
        scheduled = [
            ScheduledJob(
                record=job,
                run=_make_job_runner(provider, job, definition, identifier),
                provider_key=f"{provider_name}:{model.name}",
                supports_concurrency=provider_config.supports_concurrency,
            )
            for job in model_jobs
        ]
        try:
            scheduler.run_all(scheduled)
        except Exception as exc:  # noqa: BLE001
            # Defense in depth: the scheduler already isolates per-job
            # failures, but if something still escapes, don't let it take
            # down the remaining models either.
            logger.exception(
                "Unexpected error while benchmarking model '%s' in experiment %s; "
                "continuing with remaining models.",
                model.name,
                experiment_id,
            )
            _fail_jobs_for_models(record, [model.name], str(exc), only_pending=True, provider_name=provider_name)
        finally:
            _stop_provider(provider, provider_config)  # one server per model: stopped before the next


def _build_provider_config(provider_name: str, options: dict, provider_spec: ProviderSpec) -> ProviderConfig:
    return ProviderConfig(
        name=provider_name,
        type=provider_spec.key,
        options=options,
        template=provider_spec.resolve_template(),
        supports_concurrency=provider_spec.supports_concurrency,
        # What a result may show: the options as written (references unresolved), plus the
        # model this server was started for, which only the resolved options carry.
        recorded_options={**provider_spec.options, **({"model": options["model"]} if "model" in options else {})},
        secret_values=referenced_values(provider_spec.options),
    )


def _new_scheduler(experiment_id: str, definition: ExperimentDefinition) -> Scheduler:
    scheduler = Scheduler(
        mode=definition.execution.mode,
        workers=definition.execution.workers,
        on_status_change=lambda job, status, error: _on_job_status_change(
            experiment_id, job.record.id, status, error
        ),
    )
    with _active_lock:
        _active_schedulers[experiment_id] = scheduler
    return scheduler


def _stop_provider(provider: Provider, provider_config: ProviderConfig) -> None:
    """Stop a server for good; a failure to stop it is logged, never raised over the results."""
    try:
        provider.stop()
    except Exception:  # noqa: BLE001
        logger.exception("Error stopping provider '%s'", provider_config.name)


def _start_provider(provider: Provider) -> None:
    logger.info("Starting provider '%s'", provider.config.name)
    try:
        provider.start()
        logger.info("Provider '%s' started; waiting for readiness", provider.config.name)
        provider.wait_until_ready()
        logger.info("Provider '%s' is ready", provider.config.name)
    except Exception:
        try:
            provider.stop()
        except Exception:  # noqa: BLE001 - preserve the original startup failure
            logger.exception("Error cleaning up provider '%s' after startup failure", provider.config.name)
        raise


def _make_job_runner(provider: Provider, job: JobRecord, definition: ExperimentDefinition, identifier: str):
    """Run one job against a ready server.

    Results keep the catalogue name (``job.model``); requests carry the name
    the server answers to for ``identifier``.
    """

    def _runner() -> None:
        served_model = provider.served_model_name(identifier)
        provider.warmup_model(served_model)
        if job.kind == "load_testing":
            if definition.load_testing is None:  # Defensive: persisted malformed job.
                raise RuntimeError("LoadTesting job is missing its configuration")
            mode_name, concurrent_users = _load_testing_job_parts(job.benchmark)
            mode = next((item for item in definition.load_testing.modes if item.name == mode_name), None)
            if mode is None:
                raise RuntimeError(f"LoadTesting job refers to unknown mode '{mode_name}'")
            load_generation = definition.generation.model_dump(exclude_none=True)
            # Load-test-specific controls take precedence when explicitly
            # configured. Defaults are not considered an override.
            if "temperature" in definition.load_testing.model_fields_set:
                load_generation["temperature"] = definition.load_testing.temperature
            if "max_output_tokens" in definition.load_testing.model_fields_set:
                load_generation["max_tokens"] = definition.load_testing.max_output_tokens
            if mode.max_output_tokens is not None:
                load_generation["max_tokens"] = mode.max_output_tokens
            result = run_load_testing_test(
                provider=provider,
                model=job.model,
                served_model=served_model,
                config=definition.load_testing,
                concurrent_users=concurrent_users,
                mode=mode,
                generation=load_generation,
            )
            path = load_testing_store.append(result)
            job.result_path = str(path)
            _write_load_testing_log(job, result)
            return
        benchmark_args = dict(definition.extra_harness_args)
        generation = definition.generation.model_dump(exclude_none=True)
        benchmark_args["gen_kw"] = {**generation, **benchmark_args.get("gen_kw", {})}
        result = run_benchmark(
            provider=provider,
            model=job.model,
            served_model=served_model,
            benchmark=job.benchmark,
            experiment_id=job.experiment_id,
            job_id=job.id,
            extra_args=benchmark_args,
        )
        path = result_store.append(result)
        job.result_path = str(path)

    return _runner


def _load_testing_job_name(mode: str, concurrent_users: int) -> str:
    return f"load_testing:{mode}:{concurrent_users}"


def _load_testing_job_parts(value: str) -> tuple[str, int]:
    """Parse current jobs and the pre-modes ``load_testing-<users>`` shape."""
    if value.startswith("load_testing:"):
        _, mode, users = value.split(":", 2)
        return mode, int(users)
    return "load", int(value.removeprefix("load_testing-"))


def _write_load_testing_log(job: JobRecord, result) -> None:
    """Persist the outcome of a load-test job for the experiment log endpoint."""
    log_path = LOGS_DIR / job.experiment_id / f"{job.id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if result.status == "Incompatible":
        lines = [
            f"Load testing mode: {result.mode}",
            "Incompatible",
            *result.metrics.get("errors", []),
            "No image request was sent.",
        ]
    else:
        lines = [
            f"Load testing mode: {result.mode}",
            "Completed",
            f"Requests: {result.metrics.get('successful_requests')}/{result.metrics.get('requests')}",
            f"TTFT (reasoning) p50: {result.metrics.get('ttft_reasoning_p50_seconds')}",
            f"TTFT (perceived) p50: {result.metrics.get('ttft_p50_seconds')}",
            f"Output tok/s: {result.metrics.get('output_tokens_per_second')}",
        ]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    job.log_path = str(log_path)


def _on_job_status_change(experiment_id: str, job_id: str, status: JobStatus, error: Optional[str]) -> None:
    record = experiment_store.get(experiment_id)
    if record is None:
        return
    for job in record.jobs:
        if job.id != job_id:
            continue
        job.status = status
        if status == JobStatus.RUNNING:
            job.started_at = datetime.utcnow()
        if status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            job.finished_at = datetime.utcnow()
        if error:
            job.error = error
        break
    record.updated_at = datetime.utcnow()
    experiment_store.save(record)


def _is_cancelled(experiment_id: str) -> bool:
    record = experiment_store.get(experiment_id)
    return record is None or record.status == ExperimentStatus.CANCELLED


def _cancel_pending_jobs(experiment_id: str, provider_name: str | None = None) -> None:
    """Mark the jobs that never started as CANCELLED (all providers when none is named)."""
    record = experiment_store.get(experiment_id)
    if record is None:
        return
    changed = False
    for job in record.jobs:
        if job.status != JobStatus.PENDING:
            continue
        if provider_name is not None and job.provider_name != provider_name:
            continue
        job.status = JobStatus.CANCELLED
        job.finished_at = datetime.utcnow()
        changed = True
    if changed:
        record.updated_at = datetime.utcnow()
        experiment_store.save(record)


def _fail_jobs_for_models(
    record: ExperimentRecord,
    models: list[str],
    error: str,
    only_pending: bool = False,
    provider_name: str | None = None,
) -> None:
    """Mark every (still-pending) job for the given models as FAILED, without touching other models' jobs."""
    models_set = set(models)
    for job in record.jobs:
        if job.model not in models_set:
            continue
        if provider_name is not None and job.provider_name != provider_name:
            continue
        if only_pending and job.status != JobStatus.PENDING:
            continue
        if job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            continue
        job.status = JobStatus.FAILED
        job.error = error
        job.finished_at = datetime.utcnow()
    record.updated_at = datetime.utcnow()
    experiment_store.save(record)


def _fail_remaining_jobs(record: ExperimentRecord, error: str) -> None:
    """Used only by the top-level safety net: fail whatever hasn't finished yet."""
    for job in record.jobs:
        if job.status in (JobStatus.PENDING, JobStatus.RUNNING, JobStatus.STARTING_PROVIDER):
            job.status = JobStatus.FAILED
            job.error = error
            job.finished_at = datetime.utcnow()
    record.status = ExperimentStatus.FAILED
    record.updated_at = datetime.utcnow()
    experiment_store.save(record)


def _finalize_experiment_status(experiment_id: str) -> None:
    """
    Compute the overall experiment status from its jobs' final states. An
    experiment is COMPLETED as long as at least one job succeeded or all
    jobs were cleanly skipped -- partial success is still a completed run,
    not a failed one, since that's the whole point of the per-model/per-job
    isolation: individual breakage doesn't abort the run. Only a run where
    every single job failed is reported as an overall FAILED experiment.
    """
    record = experiment_store.get(experiment_id)
    if record is None or record.status == ExperimentStatus.CANCELLED:
        return
    statuses = [j.status for j in record.jobs]
    if not statuses:
        record.status = ExperimentStatus.COMPLETED
    elif all(s == JobStatus.FAILED for s in statuses):
        record.status = ExperimentStatus.FAILED
    else:
        record.status = ExperimentStatus.COMPLETED
    record.updated_at = datetime.utcnow()
    experiment_store.save(record)
