"""Service-level behaviour of an experiment run, without the REST layer or any real server."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from apps.api.app.services import experiment_service as service
from infrastructure.providers.base import ProviderStatus
from infrastructure.providers.model_downloads import PreparedModel
from infrastructure.storage.experiment_store import ExperimentStore
from infrastructure.storage.schemas import (
    ExperimentDefinition,
    ExperimentRecord,
    ExperimentStatus,
    JobRecord,
    JobStatus,
    LoadTestingResult,
    ProviderSpec,
)

SERVICE = "apps.api.app.services.experiment_service"


class FakeProvider:
    def __init__(self, config, fail_start=False):
        self.config = config
        self.status = ProviderStatus.STOPPED
        self.fail_start = fail_start
        self.stopped = False

    def use_prepared(self, prepared):
        pass

    def start(self):
        if self.fail_start:
            raise RuntimeError("boom")

    def wait_until_ready(self, *args, **kwargs):
        pass

    def ensure_model(self, identifier):
        pass

    def served_model_name(self, identifier):
        return f"served:{identifier}"

    def warmup_model(self, model):
        pass

    def stop(self):
        self.stopped = True


@pytest.fixture
def store(tmp_path, monkeypatch):
    stored = SimpleNamespace(appended=[], append=lambda result: tmp_path / "results.json")
    monkeypatch.setattr(service, "experiment_store", ExperimentStore(tmp_path / "experiments"))
    monkeypatch.setattr(service, "load_testing_store", stored)
    monkeypatch.setattr(service, "LOGS_DIR", tmp_path / "logs")
    return service.experiment_store


def _definition(launcher="ollama", **extra):
    return ExperimentDefinition(
        name="flow", providers=[ProviderSpec(launcher_template=launcher)], models=["m"], **extra
    )


def _load_testing():
    return {"concurrent_users": [2], "modes": [{"name": "load", "input": "hi"}]}


def _run(definition):
    record = service.create_experiment(definition)
    service._run_experiment_safe(record.id)
    return service.get_experiment(record.id)


def test_a_load_test_job_asks_the_server_for_its_own_name_and_keeps_the_catalogue_name(store, tmp_path):
    calls = []

    def run_load(provider, model, config, concurrent_users, mode, generation, served_model):
        calls.append((model, served_model, concurrent_users))
        return LoadTestingResult(model=model, provider=provider.config.type, concurrent_users=concurrent_users,
                                 input="hi", max_output_tokens=8, requests_per_user=1)

    with patch(f"{SERVICE}.create_provider", side_effect=FakeProvider), \
         patch(f"{SERVICE}.run_load_testing_test", side_effect=run_load):
        record = _run(_definition(load_testing=_load_testing()))

    assert calls == [("m", "served:m", 2)]
    assert record.status == ExperimentStatus.COMPLETED
    log = tmp_path / "logs" / record.id / f"{record.jobs[0].id}.log"
    assert "Load testing mode: load" in log.read_text()


def test_a_shared_server_that_fails_to_start_fails_only_its_own_jobs(store):
    definition = ExperimentDefinition(
        name="two", providers=[ProviderSpec(launcher_template="ollama"),
                               ProviderSpec(launcher_template="openai_compatible",
                                            options={"endpoint": "http://x/v1"})],
        models=["m"], benchmarks=["gsm8k"],
    )
    made = []

    def create(config):
        made.append(FakeProvider(config, fail_start=config.type == "ollama"))
        return made[-1]

    with patch(f"{SERVICE}.create_provider", side_effect=create), \
         patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.run_benchmark", side_effect=lambda **kw: SimpleNamespace()), \
         patch(f"{SERVICE}.result_store", SimpleNamespace(append=lambda result: "r.json")):
        record = _run(definition)

    by_provider = {job.provider_name: job for job in record.jobs}
    assert by_provider["ollama"].status == JobStatus.FAILED
    assert by_provider["ollama"].error == "boom"
    assert by_provider["openai_compatible"].status == JobStatus.COMPLETED
    assert all(provider.stopped for provider in made if provider.config.type == "openai_compatible")



def test_an_unexpected_error_leaves_the_experiment_failed_not_running(store):
    record = service.create_experiment(_definition(benchmarks=["gsm8k"]))

    with patch(f"{SERVICE}._run_experiment", side_effect=RuntimeError("bug")):
        service._run_experiment_safe(record.id)

    stored = service.get_experiment(record.id)
    assert stored.status == ExperimentStatus.FAILED
    assert stored.jobs[0].error == "Unexpected orchestration error: bug"


def test_experiments_interrupted_by_a_restart_are_marked_failed(store):
    running = ExperimentRecord(
        definition=_definition(), status=ExperimentStatus.RUNNING,
        jobs=[JobRecord(experiment_id="x", provider_name="ollama", model="m", benchmark="gsm8k",
                        status=JobStatus.RUNNING)],
    )
    done = ExperimentRecord(definition=_definition(), status=ExperimentStatus.COMPLETED)
    store.save(running)
    store.save(done)

    assert service.recover_interrupted_experiments() == 1

    recovered = store.get(running.id)
    assert recovered.status == ExperimentStatus.FAILED
    assert "interrupted" in recovered.jobs[0].error
    assert store.get(done.id).status == ExperimentStatus.COMPLETED


def test_cancelling_a_running_experiment_marks_it_cancelled(store):
    record = ExperimentRecord(definition=_definition(), status=ExperimentStatus.RUNNING)
    store.save(record)

    assert service.cancel_experiment(record.id) is True
    assert store.get(record.id).status == ExperimentStatus.CANCELLED
    assert service.cancel_experiment(record.id) is False
    assert service.cancel_experiment("missing") is False


def test_an_experiment_whose_jobs_all_failed_is_failed_and_a_partial_one_is_completed(store):
    record = ExperimentRecord(definition=_definition(), status=ExperimentStatus.RUNNING, jobs=[
        JobRecord(experiment_id="x", provider_name="ollama", model="m", benchmark="a", status=JobStatus.FAILED),
        JobRecord(experiment_id="x", provider_name="ollama", model="m", benchmark="b", status=JobStatus.FAILED),
    ])
    store.save(record)
    service._finalize_experiment_status(record.id)
    assert store.get(record.id).status == ExperimentStatus.FAILED

    record.jobs[1].status = JobStatus.COMPLETED
    record.status = ExperimentStatus.RUNNING
    store.save(record)
    service._finalize_experiment_status(record.id)
    assert store.get(record.id).status == ExperimentStatus.COMPLETED


def _result(model="m", provider="vllm"):
    return LoadTestingResult(model=model, provider=provider, concurrent_users=2, input="hi",
                             max_output_tokens=8, requests_per_user=1)


def _cycled(launcher="vllm", models=("org/a", "org/b"), **spec):
    return ExperimentDefinition(
        name="cycle", providers=[ProviderSpec(launcher_template=launcher, **spec)],
        models=list(models), load_testing=_load_testing(),
    )


def test_every_server_is_stopped_when_its_experiment_is_done(store):
    made = []
    with patch(f"{SERVICE}.create_provider", side_effect=lambda cfg: made.append(FakeProvider(cfg)) or made[-1]), \
         patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.run_load_testing_test", return_value=_result()):
        _run(_cycled())

    assert [provider.stopped for provider in made] == [True, True], "one server per model, all stopped"


@pytest.mark.parametrize("launcher", ["ollama", "vllm"])
def test_a_cancel_that_arrives_while_the_server_starts_runs_no_job(store, launcher):
    """The server was started before the cancel was seen; no benchmark may run on it."""
    made, holder = [], {}

    class CancelWhileStarting(FakeProvider):
        def wait_until_ready(self, *args, **kwargs):
            service.cancel_experiment(holder["id"])

    def create(config):
        made.append(CancelWhileStarting(config))
        return made[-1]

    record = service.create_experiment(_cycled(launcher, models=("org/a",)))
    holder["id"] = record.id
    with patch(f"{SERVICE}.create_provider", side_effect=create), \
         patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.run_load_testing_test", return_value=_result()) as run:
        service._run_experiment_safe(record.id)

    final = service.get_experiment(record.id)
    run.assert_not_called()
    assert made[0].stopped is True, "a cancelled run must not leave its server running"
    assert final.status == ExperimentStatus.CANCELLED
    assert [job.status for job in final.jobs] == [JobStatus.CANCELLED]


def test_a_cancel_during_one_model_cancels_the_models_that_never_ran(store):
    made, holder = [], {}

    def run_load(*args, **kwargs):
        service.cancel_experiment(holder["id"])
        return _result()

    record = service.create_experiment(_cycled())
    holder["id"] = record.id
    with patch(f"{SERVICE}.create_provider", side_effect=lambda cfg: made.append(FakeProvider(cfg)) or made[-1]), \
         patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.run_load_testing_test", side_effect=run_load):
        service._run_experiment_safe(record.id)

    final = service.get_experiment(record.id)
    assert len(made) == 1, "no server may be started for a model after the cancel"
    assert made[0].stopped is True
    assert final.status == ExperimentStatus.CANCELLED
    assert {job.model: job.status for job in final.jobs}["org/b"] == JobStatus.CANCELLED


# -- keys and tokens that refer to the environment ------------------------------------------------


def _stored_text(tmp_path):
    return "".join(path.read_text() for path in (tmp_path / "experiments").glob("*.json"))


def test_a_key_that_refers_to_the_environment_is_read_at_launch_and_never_stored(store, tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_KEY", "sk-live-123")
    definition = ExperimentDefinition(
        name="k", models=["m"], benchmarks=["gsm8k"],
        providers=[ProviderSpec(launcher_template="openai_compatible", options={
            "endpoint": "http://x/v1", "api_key": "${BENCHLAB_TEST_KEY}"})],
    )
    made = []

    def create(config):
        made.append(FakeProvider(config))
        return made[-1]

    with patch(f"{SERVICE}.create_provider", side_effect=create), \
         patch(f"{SERVICE}.run_benchmark", side_effect=lambda **kw: SimpleNamespace()), \
         patch(f"{SERVICE}.result_store", SimpleNamespace(append=lambda result: "r.json")):
        record = _run(definition)

    assert made[0].config.options["api_key"] == "sk-live-123"
    assert record.status == ExperimentStatus.COMPLETED
    assert "sk-live-123" not in _stored_text(tmp_path)
    assert "${BENCHLAB_TEST_KEY}" in _stored_text(tmp_path)


def test_a_token_is_resolved_for_the_download_and_for_the_launch_of_a_cycled_server(store, monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_HF", "hf_abc")
    definition = ExperimentDefinition(
        name="k", models=["m"], load_testing=_load_testing(),
        providers=[ProviderSpec(launcher_template="vllm", options={"hf_token": "${BENCHLAB_TEST_HF}"})],
    )
    made, downloads = [], []

    def run_load(provider, model, config, concurrent_users, mode, generation, served_model):
        return LoadTestingResult(model=model, provider="vllm", concurrent_users=concurrent_users,
                                 input="hi", max_output_tokens=8, requests_per_user=1)

    with patch(f"{SERVICE}.create_provider", side_effect=lambda c: made.append(FakeProvider(c)) or made[-1]), \
         patch(f"{SERVICE}.prepare_model",
               side_effect=lambda template, ident, options: downloads.append(options) or PreparedModel()), \
         patch(f"{SERVICE}.run_load_testing_test", side_effect=run_load):
        _run(definition)

    assert downloads[0]["hf_token"] == "hf_abc"
    assert made[0].config.options["hf_token"] == "hf_abc"


def test_a_variable_that_is_not_set_fails_that_providers_jobs_before_anything_starts(store, monkeypatch):
    monkeypatch.delenv("BENCHLAB_TEST_NOPE", raising=False)
    definition = ExperimentDefinition(
        name="two", models=["m"], benchmarks=["gsm8k"],
        providers=[
            ProviderSpec(launcher_template="vllm", options={"hf_token": "${BENCHLAB_TEST_NOPE}"}),
            ProviderSpec(launcher_template="openai_compatible", options={"endpoint": "http://x/v1"}),
        ],
    )
    made = []

    with patch(f"{SERVICE}.create_provider", side_effect=lambda c: made.append(FakeProvider(c)) or made[-1]), \
         patch(f"{SERVICE}.prepare_model") as prepare, \
         patch(f"{SERVICE}.run_benchmark", side_effect=lambda **kw: SimpleNamespace()), \
         patch(f"{SERVICE}.result_store", SimpleNamespace(append=lambda result: "r.json")):
        record = _run(definition)

    by_provider = {job.provider_name: job for job in record.jobs}
    assert by_provider["vllm"].status == JobStatus.FAILED
    assert "BENCHLAB_TEST_NOPE" in by_provider["vllm"].error
    assert "hf_token" in by_provider["vllm"].error
    assert by_provider["openai_compatible"].status == JobStatus.COMPLETED
    assert [provider.config.type for provider in made] == ["openai_compatible"]
    prepare.assert_not_called()


def test_the_results_record_the_references_and_the_log_never_the_values(store, monkeypatch):
    """`extra_args: [--api-key, ${K}]` is a normal way to pass a key: it must not be copied into results."""
    monkeypatch.setenv("BENCHLAB_TEST_KEY", "sk-live-123")
    definition = ExperimentDefinition(
        name="k", models=["m"], load_testing=_load_testing(),
        providers=[ProviderSpec(launcher_template="vllm",
                                options={"extra_args": ["--api-key", "${BENCHLAB_TEST_KEY}"]})],
    )
    seen = []

    def run_load(provider, model, config, concurrent_users, mode, generation, served_model):
        seen.append(provider.config)
        return LoadTestingResult(model=model, provider="vllm", concurrent_users=concurrent_users,
                                 input="hi", max_output_tokens=8, requests_per_user=1)

    with patch(f"{SERVICE}.create_provider", side_effect=FakeProvider), \
         patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.run_load_testing_test", side_effect=run_load):
        _run(definition)

    config = seen[0]
    assert config.options["extra_args"] == ["--api-key", "sk-live-123"]
    assert config.recorded["extra_args"] == ["--api-key", "${BENCHLAB_TEST_KEY}"]
    assert "sk-live-123" in config.secret_values


def test_an_option_that_cannot_be_converted_fails_only_that_provider_and_never_quotes_the_value(store, monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_SECRET", "sk-live-abc")
    definition = ExperimentDefinition(
        name="two", models=["m"], benchmarks=["gsm8k"],
        providers=[
            ProviderSpec(launcher_template="openai_compatible", name="a", options={
                "endpoint": "http://x/v1", "ready_timeout_seconds": "${BENCHLAB_TEST_SECRET}"}),
            ProviderSpec(launcher_template="openai_compatible", name="b", options={"endpoint": "http://x/v1"}),
        ],
    )
    made = []

    with patch(f"{SERVICE}.create_provider", side_effect=lambda c: made.append(FakeProvider(c)) or made[-1]), \
         patch(f"{SERVICE}.run_benchmark", side_effect=lambda **kw: SimpleNamespace()), \
         patch(f"{SERVICE}.result_store", SimpleNamespace(append=lambda result: "r.json")):
        record = _run(definition)

    by_provider = {job.provider_name: job for job in record.jobs}
    assert by_provider["a"].status == JobStatus.FAILED
    assert "ready_timeout_seconds" in by_provider["a"].error
    assert "sk-live-abc" not in by_provider["a"].error
    assert by_provider["b"].status == JobStatus.COMPLETED
    assert [provider.config.name for provider in made] == ["b"]


def test_a_variable_that_is_set_but_empty_fails_the_provider(store, monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_EMPTY", "")
    definition = ExperimentDefinition(
        name="e", models=["m"], benchmarks=["gsm8k"],
        providers=[ProviderSpec(launcher_template="openai_compatible", options={
            "endpoint": "http://x/v1", "api_key": "${BENCHLAB_TEST_EMPTY}"})],
    )

    with patch(f"{SERVICE}.create_provider") as create:
        record = _run(definition)

    assert record.jobs[0].status == JobStatus.FAILED
    assert "BENCHLAB_TEST_EMPTY" in record.jobs[0].error
    create.assert_not_called()


# -- the load-test guarantees hold when the experiment runs, not only when it is created ---------


def _load_tested(**options):
    return ExperimentDefinition(
        name="guarded", models=["m"], load_testing=_load_testing(),
        providers=[ProviderSpec(launcher_template="vllm", options=options)],
    )


def _run_without_servers(record_id):
    with patch(f"{SERVICE}.create_provider") as create, patch(f"{SERVICE}.prepare_model") as prepare:
        service._run_experiment_safe(record_id)
    create.assert_not_called()
    prepare.assert_not_called()
    return service.get_experiment(record_id)


def test_a_cache_switched_on_after_the_experiment_was_created_fails_its_jobs_when_it_runs(store, monkeypatch):
    monkeypatch.delenv("ENABLE_PREFIX_CACHE", raising=False)
    record = service.create_experiment(_load_tested())
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "true")

    final = _run_without_servers(record.id)

    assert [job.status for job in final.jobs] == [JobStatus.FAILED]
    assert "ENABLE_PREFIX_CACHE" in final.jobs[0].error


def test_a_variable_changed_to_a_forbidden_flag_after_creation_fails_that_providers_jobs(store, monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_ARGS", "--enforce-eager")
    record = service.create_experiment(_load_tested(extra_args="${BENCHLAB_TEST_ARGS}"))
    monkeypatch.setenv("BENCHLAB_TEST_ARGS", "--enable-prefix-caching")

    final = _run_without_servers(record.id)

    assert [job.status for job in final.jobs] == [JobStatus.FAILED]
    assert "--enable-prefix-caching" in final.jobs[0].error
    assert "enforce-eager" not in final.jobs[0].error


def test_a_cache_flag_that_only_appears_after_expansion_is_refused_at_creation(store, monkeypatch):
    monkeypatch.delenv("BENCHLAB_TEST_N", raising=False)
    definition = _load_tested(extra_args="${BENCHLAB_TEST_N:---enable-prefix-caching ${BENCHLAB_TEST_B}}")

    assert any("--enable-prefix-caching" in problem for problem in service.option_problems(definition))
