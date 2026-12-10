"""
End-to-end regression tests for the experiment workflow through the real REST API.

This exercises `apps.api.app.services.experiment_service` exactly as the API
does (create -> run -> poll), with fake providers and a fake harness standing
in for the launched servers and lm-evaluation-harness, so it runs anywhere
without dependencies. It guards, among others, against a real bug found during
development: an early version only caught `(ProviderError, ValueError)` when a
provider failed to start, so any other exception type (an httpx timeout, ...)
escaped, tripped the top-level safety net, and incorrectly failed every
remaining model in the experiment instead of just the broken one.

Run with:
    PYTHONPATH=. python -m pytest tests/test_experiment_fault_isolation_e2e.py
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from apps.api.app.main import app
from apps.api.app.services import experiment_service
from infrastructure.providers.base import ModelInfo, ProviderStatus
from infrastructure.providers.model_downloads import PreparedModel
from infrastructure.storage.experiment_store import ExperimentStore
from infrastructure.storage.schemas import BenchmarkResult, ResultMetadata

# The API only answers under local host names (TrustedHostMiddleware).
client = TestClient(app, base_url="http://localhost:8000")
SERVICE = "apps.api.app.services.experiment_service"


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    """Experiments and results of these tests never reach the real data directories.

    Equivalent items are skipped by looking at past experiments, so a shared
    store would make a second run of the same test find nothing to do.
    """
    stored = SimpleNamespace(append=lambda result: tmp_path / "results.json")
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path / "experiments"))
    monkeypatch.setattr(experiment_service, "result_store", stored)
    monkeypatch.setattr(experiment_service, "load_testing_store", stored)
    monkeypatch.setattr(experiment_service, "LOGS_DIR", tmp_path / "logs")


class _FakeProvider:
    """Stands in for a launched server; fails to start for chosen models."""

    def __init__(self, config, fail_models: set[str] = frozenset(), fail_downloads: set[str] = frozenset(),
                 events: list | None = None):
        self.config = config
        self.status = ProviderStatus.STOPPED
        self._fail_models = fail_models
        self._fail_downloads = fail_downloads
        self.events = events if events is not None else []
        self.prepared = None

    def use_prepared(self, prepared):
        self.prepared = prepared

    def start(self):
        model = self.config.options.get("model")
        self.events.append(("start", model))
        if model in self._fail_models:
            # Deliberately a generic exception, NOT ProviderError, to prove
            # the fix isn't type-specific.
            raise Exception(f"simulated failure starting provider for {model}")

    def wait_until_ready(self, timeout=300, poll_interval=2):
        pass

    def ensure_model(self, identifier):
        self.events.append(("ensure", identifier))
        if identifier in self._fail_downloads:
            raise RuntimeError("download failed")

    def served_model_name(self, identifier):
        return f"served/{identifier}"

    def warmup_model(self, model):
        pass

    def stop(self):
        self.events.append(("stop", self.config.options.get("model")))

    def list_models(self):
        return [ModelInfo(id="x", name="x")]

    def endpoint(self):
        return "http://fake/v1"

    def harness_model_type(self):
        return "local-chat-completions"

    def harness_model_args(self, model):
        return f"model={model}"


def _fake_run_benchmark(provider, model, benchmark, experiment_id, job_id, extra_args=None,
                        on_log_line=None, served_model=None):
    return BenchmarkResult(
        metadata=ResultMetadata(model=model, provider=provider.config.type, benchmark=benchmark),
        metrics={"acc": 0.5},
        raw={"served_model": served_model},
    )


def _run_experiment_and_wait(definition: dict) -> dict:
    r = client.post("/api/v1/experiments", json=definition)
    assert r.status_code == 201, r.text
    exp_id = r.json()["id"]

    r = client.post(f"/api/v1/experiments/{exp_id}/run")
    assert r.status_code == 200, r.text

    record = None
    for _ in range(100):
        record = client.get(f"/api/v1/experiments/{exp_id}").json()
        if record["status"] in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.1)
    assert record is not None
    return record


def _statuses_by_model(record: dict) -> dict[str, set[str]]:
    statuses: dict[str, set[str]] = {}
    for job in record["jobs"]:
        statuses.setdefault(job["model"], set()).add(job["status"])
    return statuses


def test_single_model_provider_start_failure_is_isolated_to_that_model():
    """A server that fails to start for ONE model must not affect the other models."""
    with patch(f"{SERVICE}.create_provider",
               side_effect=lambda cfg: _FakeProvider(cfg, fail_models={"broken-model"})), \
         patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.run_benchmark", side_effect=_fake_run_benchmark):
        record = _run_experiment_and_wait({
            "name": "e2e-single-model-provider-failure",
            "providers": [{"launcher_template": "vllm"}],
            "models": ["good-model-1", "broken-model", "good-model-2"],
            "benchmarks": ["mmlu", "gsm8k"],
            "execution": {"mode": "sequential", "workers": 1},
        })

    statuses = _statuses_by_model(record)
    assert statuses["good-model-1"] == {"completed"}
    assert statuses["good-model-2"] == {"completed"}
    assert statuses["broken-model"] == {"failed"}
    assert record["status"] == "completed", "partial success must still be an overall COMPLETED experiment"


def test_model_downloads_finish_before_servers_start_and_failures_are_isolated():
    prepared = []
    events: list = []

    def prepare(template, model, options):
        prepared.append(model)
        if model == "bad-model":
            raise RuntimeError("download failed")
        return PreparedModel(model_path=f"/models/{model}")

    def create(config):
        assert prepared == ["good-model", "bad-model"], "every download precedes the first server start"
        return _FakeProvider(config, events=events)

    with patch(f"{SERVICE}.prepare_model", side_effect=prepare), \
         patch(f"{SERVICE}.create_provider", side_effect=create), \
         patch(f"{SERVICE}.run_benchmark", side_effect=_fake_run_benchmark):
        record = _run_experiment_and_wait({
            "name": "e2e-model-preparation-isolation",
            "providers": [{"launcher_template": "vllm"}],
            "models": ["good-model", "bad-model"],
            "benchmarks": ["gsm8k"],
        })

    assert {m: s for m, s in _statuses_by_model(record).items()} == {
        "good-model": {"completed"}, "bad-model": {"failed"}
    }
    failed = next(job for job in record["jobs"] if job["model"] == "bad-model")
    assert failed["error"] == "Model download failed: download failed"
    assert events == [("start", "good-model"), ("stop", "good-model")]


def test_the_prepared_model_reaches_the_provider_before_it_starts():
    providers: list[_FakeProvider] = []

    def create(config):
        providers.append(_FakeProvider(config))
        return providers[-1]

    with patch(f"{SERVICE}.prepare_model", return_value=PreparedModel(model_path="/models/m.gguf")), \
         patch(f"{SERVICE}.create_provider", side_effect=create), \
         patch(f"{SERVICE}.run_benchmark", side_effect=_fake_run_benchmark):
        _run_experiment_and_wait({
            "name": "e2e-prepared", "providers": [{"launcher_template": "llamacpp"}],
            "models": ["m"], "benchmarks": ["gsm8k"],
        })

    assert providers[0].prepared == PreparedModel(model_path="/models/m.gguf")


def test_a_shared_server_starts_once_and_downloads_every_model_before_the_jobs():
    events: list = []

    def create(config):
        return _FakeProvider(config, fail_downloads={"bad-model"}, events=events)

    def run(*args, **kwargs):
        assert [e for e in events if e[0] == "ensure"] == [("ensure", "good-model"), ("ensure", "bad-model")]
        return _fake_run_benchmark(*args, **kwargs)

    with patch(f"{SERVICE}.create_provider", side_effect=create), \
         patch(f"{SERVICE}.run_benchmark", side_effect=run):
        record = _run_experiment_and_wait({
            "name": "e2e-ollama-preparation",
            "providers": [{"launcher_template": "ollama"}],
            "models": ["good-model", "bad-model"],
            "benchmarks": ["gsm8k"],
        })

    assert _statuses_by_model(record) == {"good-model": {"completed"}, "bad-model": {"failed"}}
    assert [e for e in events if e[0] == "start"] == [("start", None)], "a shared server starts exactly once"
    assert events[-1][0] == "stop"


def test_each_launcher_serves_its_own_identifier_and_results_keep_the_catalogue_name():
    options_seen: dict[str, str] = {}
    served: list[tuple[str, str | None]] = []

    def create(config):
        options_seen[config.type] = config.options.get("model")
        return _FakeProvider(config)

    def run(provider, model, benchmark, experiment_id, job_id, extra_args=None, on_log_line=None,
            served_model=None):
        served.append((model, served_model))
        return _fake_run_benchmark(provider, model, benchmark, experiment_id, job_id, served_model=served_model)

    with patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.create_provider", side_effect=create), \
         patch(f"{SERVICE}.run_benchmark", side_effect=run):
        record = _run_experiment_and_wait({
            "name": "e2e-catalogue",
            "providers": [{"launcher_template": "vllm"}, {"launcher_template": "llamacpp"}],
            "models": [{"name": "qwen", "serve": {"vllm": "Qwen/Qwen3-8B", "llamacpp": "Qwen/Qwen3-8B-GGUF"}}],
            "benchmarks": ["gsm8k"],
        })

    assert record["status"] == "completed"
    assert options_seen == {"vllm": "Qwen/Qwen3-8B", "llamacpp": "Qwen/Qwen3-8B-GGUF"}
    assert sorted(served) == [("qwen", "served/Qwen/Qwen3-8B"), ("qwen", "served/Qwen/Qwen3-8B-GGUF")]
    assert {job["model"] for job in record["jobs"]} == {"qwen"}


def test_a_launcher_without_an_identifier_for_a_model_gets_no_jobs_for_it():
    with patch(f"{SERVICE}.prepare_model", return_value=PreparedModel()), \
         patch(f"{SERVICE}.create_provider", side_effect=lambda cfg: _FakeProvider(cfg)), \
         patch(f"{SERVICE}.run_benchmark", side_effect=_fake_run_benchmark):
        record = _run_experiment_and_wait({
            "name": "e2e-skipped-launcher",
            "providers": [{"launcher_template": "vllm"}, {"launcher_template": "llamacpp"}],
            "models": [
                {"name": "only-vllm", "serve": {"vllm": "org/only-vllm"}},
                {"name": "only-llamacpp", "serve": {"llamacpp": "org/only-llamacpp-GGUF"}},
            ],
            "benchmarks": ["gsm8k"],
        })

    pairs = sorted((job["provider_name"], job["model"]) for job in record["jobs"])
    assert pairs == [("llamacpp", "only-llamacpp"), ("vllm", "only-vllm")]
    assert record["status"] == "completed"
