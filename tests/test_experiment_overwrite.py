import logging

from infrastructure.storage.experiment_store import ExperimentStore
from infrastructure.storage.schemas import ExperimentDefinition, ExperimentStatus, JobStatus, ProviderSpec
from apps.api.app.services import experiment_service


def _finish(record, status=JobStatus.COMPLETED):
    """Mark every job of a created experiment as finished, as a run would."""
    for job in record.jobs:
        job.status = status
    experiment_service.experiment_store.save(record)


def _definition(benchmarks, limit=50):
    return ExperimentDefinition(
        name="test", providers=[ProviderSpec(launcher_template="ollama")],
        models=["model"], benchmarks=benchmarks, extra_harness_args={"limit": limit},
    )


def test_equivalence_is_checked_per_benchmark_and_overwrite_bypasses_it(tmp_path, monkeypatch):
    store = ExperimentStore(tmp_path)
    monkeypatch.setattr(experiment_service, "experiment_store", store)

    first = experiment_service.create_experiment(_definition(["gsm8k"]))
    _finish(first)
    second = experiment_service.create_experiment(_definition(["gsm8k", "truthfulqa_gen"]))
    assert [job.benchmark for job in second.jobs] == ["truthfulqa_gen"]
    assert second.__dict__["skipped_items"][0]["existing_experiment_id"] == first.id

    overwritten = experiment_service.create_experiment(_definition(["gsm8k", "truthfulqa_gen"]), overwrite=True)
    assert {job.benchmark for job in overwritten.jobs} == {"gsm8k", "truthfulqa_gen"}


def test_changed_parameter_runs_the_benchmark_again(tmp_path, monkeypatch):
    store = ExperimentStore(tmp_path)
    monkeypatch.setattr(experiment_service, "experiment_store", store)
    _finish(experiment_service.create_experiment(_definition(["gsm8k"], limit=50)))
    changed = experiment_service.create_experiment(_definition(["gsm8k"], limit=100))
    assert len(changed.jobs) == 1
    assert changed.__dict__["skipped_items"] == []


def _catalogue_definition(serve):
    return ExperimentDefinition(
        name="catalogue",
        providers=[ProviderSpec(launcher_template="vllm"), ProviderSpec(launcher_template="llamacpp")],
        models=[{"name": "qwen", "serve": serve}], benchmarks=["gsm8k"],
    )


def test_a_launcher_without_an_identifier_for_a_model_gets_no_job(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))

    record = experiment_service.create_experiment(_catalogue_definition({"vllm": "Qwen/Qwen3-8B"}))

    assert [(job.provider_name, job.model) for job in record.jobs] == [("vllm", "qwen")]


def test_serving_a_model_through_another_identifier_is_a_new_measurement(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    _finish(experiment_service.create_experiment(_catalogue_definition({"vllm": "Qwen/Qwen3-8B"})))

    same = experiment_service.create_experiment(_catalogue_definition({"vllm": "Qwen/Qwen3-8B"}))
    changed = experiment_service.create_experiment(_catalogue_definition({"vllm": "Qwen/Qwen3-8B-Instruct"}))

    assert same.jobs == []
    assert [job.provider_name for job in changed.jobs] == ["vllm"]


def test_running_the_same_file_again_runs_only_what_did_not_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    first = experiment_service.create_experiment(_definition(["gsm8k", "truthfulqa_gen"]))
    first.jobs[0].status = JobStatus.COMPLETED
    first.jobs[1].status = JobStatus.FAILED
    experiment_service.experiment_store.save(first)

    again = experiment_service.create_experiment(_definition(["gsm8k", "truthfulqa_gen"]))

    assert [job.benchmark for job in again.jobs] == ["truthfulqa_gen"]
    assert [item["benchmark"] for item in again.__dict__["skipped_items"]] == ["gsm8k"]


def test_an_experiment_that_never_ran_does_not_make_the_same_items_look_done(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    experiment_service.create_experiment(_definition(["gsm8k"]))

    again = experiment_service.create_experiment(_definition(["gsm8k"]))

    assert [job.benchmark for job in again.jobs] == ["gsm8k"]


def test_a_catalogue_that_skips_models_is_created_with_warnings_instead_of_failing(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    definition = ExperimentDefinition(
        name="typo",
        providers=[ProviderSpec(launcher_template="vllm"), ProviderSpec(launcher_template="llamacpp")],
        models=[{"name": "typoed", "serve": {"vlmm": "org/m"}}, {"name": "ok", "serve": {"vllm": "org/ok"}}],
        benchmarks=["gsm8k"],
    )

    with caplog.at_level(logging.WARNING):
        record = experiment_service.create_experiment(definition)

    warnings = definition.catalogue_warnings()
    assert any("vlmm" in warning for warning in warnings)
    assert [(job.provider_name, job.model) for job in record.jobs] == [("vllm", "ok")]
    assert all(any(warning in message for message in caplog.messages) for warning in warnings)


def test_adding_a_launcher_to_the_catalogue_does_not_rerun_what_already_completed(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    _finish(experiment_service.create_experiment(_catalogue_definition({"vllm": "Qwen/Qwen3-8B"})))

    grown = experiment_service.create_experiment(
        _catalogue_definition({"vllm": "Qwen/Qwen3-8B", "llamacpp": "Qwen/Qwen3-8B-GGUF:Q4_K_M"})
    )

    assert [job.provider_name for job in grown.jobs] == ["llamacpp"]


def test_fixing_the_identifier_of_the_launcher_that_failed_reruns_only_that_launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    both = {"vllm": "Qwen/Qwen3-8B", "llamacpp": "Qwen/Qwen3-8B-GGUF:Q4_K_M"}
    first = experiment_service.create_experiment(_catalogue_definition(both))
    statuses = {"vllm": JobStatus.COMPLETED, "llamacpp": JobStatus.FAILED}
    for job in first.jobs:
        job.status = statuses[job.provider_name]
    experiment_service.experiment_store.save(first)

    fixed = experiment_service.create_experiment(
        _catalogue_definition({**both, "llamacpp": "Qwen/Qwen3-8B-GGUF:Q8_0"})
    )

    assert [job.provider_name for job in fixed.jobs] == ["llamacpp"]


def _load_definition(users):
    return ExperimentDefinition(
        name="load", providers=[ProviderSpec(launcher_template="ollama")], models=["model"], benchmarks=[],
        load_testing={"concurrent_users": users, "modes": [{"name": "load", "input": "hi"}]},
    )


def test_only_the_load_test_levels_that_did_not_complete_run_again(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    first = experiment_service.create_experiment(_load_definition([1, 2]))
    first.jobs[0].status, first.jobs[1].status = JobStatus.COMPLETED, JobStatus.FAILED
    experiment_service.experiment_store.save(first)

    again = experiment_service.create_experiment(_load_definition([1, 2]))

    assert [job.benchmark for job in again.jobs] == ["load_testing:load:2"]


def test_two_instances_of_one_launcher_are_tracked_separately(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))

    def definition():
        return ExperimentDefinition(
            name="two", models=["m"], benchmarks=["gsm8k"],
            providers=[ProviderSpec(launcher_template="openai_compatible", name=name,
                                    options={"endpoint": f"http://{name}/v1"}) for name in ("a", "b")],
        )

    first = experiment_service.create_experiment(definition())
    for job in first.jobs:
        job.status = JobStatus.COMPLETED if job.provider_name == "a" else JobStatus.FAILED
    experiment_service.experiment_store.save(first)

    again = experiment_service.create_experiment(definition())

    assert [job.provider_name for job in again.jobs] == ["b"]


def test_an_item_that_is_still_running_elsewhere_is_not_started_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    running = experiment_service.create_experiment(_definition(["gsm8k"]))
    running.status = ExperimentStatus.RUNNING
    running.jobs[0].status = JobStatus.RUNNING
    experiment_service.experiment_store.save(running)

    again = experiment_service.create_experiment(_definition(["gsm8k"]))

    assert again.jobs == []
    assert again.__dict__["skipped_items"][0]["existing_experiment_id"] == running.id


def test_items_completed_under_two_configurations_are_matched_against_both(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path))
    _finish(experiment_service.create_experiment(_definition(["gsm8k"], limit=50)))
    _finish(experiment_service.create_experiment(_definition(["gsm8k"], limit=100)))

    again = experiment_service.create_experiment(_definition(["gsm8k"], limit=50))

    assert again.jobs == []
