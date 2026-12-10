"""Keys that refer to the environment: checked when an experiment is created, forwarded when probing."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from apps.api.app.main import app
from apps.api.app.services import experiment_service
from infrastructure.providers.base import ModelInfo
from infrastructure.storage.experiment_store import ExperimentStore

client = TestClient(app, base_url="http://localhost:8000")


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment_service, "experiment_store", ExperimentStore(tmp_path / "experiments"))


def _body(api_key: str) -> dict:
    return {
        "name": "keys",
        "providers": [{"launcher_template": "openai_compatible",
                       "options": {"endpoint": "http://x/v1", "api_key": api_key}}],
        "models": ["m"], "benchmarks": ["gsm8k"],
    }


def test_an_experiment_that_refers_to_an_unset_variable_is_refused_with_the_variable_named(monkeypatch):
    monkeypatch.delenv("BENCHLAB_TEST_NOPE", raising=False)

    response = client.post("/api/v1/experiments", json=_body("${BENCHLAB_TEST_NOPE}"))

    assert response.status_code == 422
    assert "BENCHLAB_TEST_NOPE" in response.text
    assert "api_key" in response.text


def test_an_experiment_whose_variables_are_set_is_stored_with_the_reference_not_the_value(monkeypatch, tmp_path):
    monkeypatch.setenv("BENCHLAB_TEST_KEY", "sk-live-123")

    response = client.post("/api/v1/experiments", json=_body("${BENCHLAB_TEST_KEY}"))

    assert response.status_code == 201
    assert "sk-live-123" not in response.text
    stored = "".join(path.read_text() for path in (tmp_path / "experiments").glob("*.json"))
    assert "${BENCHLAB_TEST_KEY}" in stored
    assert "sk-live-123" not in stored


def test_an_experiment_with_an_option_that_cannot_be_converted_is_refused_without_quoting_it(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_SECRET", "sk-live-abc")
    body = _body("k")
    body["providers"][0]["options"]["ready_timeout_seconds"] = "${BENCHLAB_TEST_SECRET}"

    response = client.post("/api/v1/experiments", json=body)

    assert response.status_code == 422
    assert "ready_timeout_seconds" in response.text
    assert "sk-live-abc" not in response.text


def test_probing_an_endpoint_reads_the_key_from_the_environment(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_KEY", "sk-live-123")
    seen = {}

    class Probe:
        def __init__(self, config):
            seen.update(config.options)

        def list_models(self):
            return [ModelInfo(id="m", name="m")]

    with patch("apps.api.app.api.routes.providers.create_provider", side_effect=Probe):
        response = client.post("/api/v1/providers/openai_compatible/models",
                               json={"endpoint": "http://x/v1", "api_key": "${BENCHLAB_TEST_KEY}"})

    assert response.status_code == 200
    assert seen["api_key"] == "sk-live-123"


def test_probing_with_an_unset_variable_says_which(monkeypatch):
    monkeypatch.delenv("BENCHLAB_TEST_NOPE", raising=False)

    response = client.post("/api/v1/providers/openai_compatible/models",
                           json={"endpoint": "http://x/v1", "api_key": "${BENCHLAB_TEST_NOPE}"})

    assert response.status_code == 400
    assert "BENCHLAB_TEST_NOPE" in response.text


def test_a_page_of_another_site_cannot_make_the_probe_send_an_environment_variable_out(monkeypatch):
    """The probe sends the key to the endpoint it is given: that must not be triggerable by a web page."""
    monkeypatch.setenv("BENCHLAB_TEST_KEY", "sk-live-123")

    with patch("apps.api.app.api.routes.providers.create_provider") as create:
        as_get = client.get("/api/v1/providers/openai_compatible/models", params={
            "endpoint": "https://evil.example/v1", "api_key": "${BENCHLAB_TEST_KEY}"},
            headers={"Sec-Fetch-Site": "cross-site"})
        as_post = client.post("/api/v1/providers/openai_compatible/models",
                              json={"endpoint": "https://evil.example/v1", "api_key": "${BENCHLAB_TEST_KEY}"},
                              headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})

    assert as_get.status_code == 403
    assert as_post.status_code == 403
    create.assert_not_called()


def test_creating_an_experiment_reports_what_it_skips_as_warnings_in_the_response():
    body = {
        "name": "catalogue",
        "providers": [{"launcher_template": "vllm"}],
        "models": [{"name": "typoed", "serve": {"vlmm": "org/m"}}, "plain"],
        "benchmarks": ["gsm8k"],
    }

    response = client.post("/api/v1/experiments", json=body)

    assert response.status_code == 201
    payload = response.json()
    assert any("vlmm" in warning for warning in payload["warnings"])
    assert [job["model"] for job in payload["jobs"]] == ["plain"]


def test_an_experiment_read_back_later_still_carries_its_warnings():
    body = {
        "name": "catalogue",
        "providers": [{"launcher_template": "vllm"}, {"launcher_template": "llamacpp"}],
        "models": [{"name": "m", "serve": {"vllm": "org/m"}}],
        "benchmarks": ["gsm8k"],
    }
    created = client.post("/api/v1/experiments", json=body).json()

    read_back = client.get(f"/api/v1/experiments/{created['id']}").json()

    assert read_back["warnings"] == created["warnings"]
    assert any("llamacpp" in warning for warning in read_back["warnings"])


def _load_body(**options):
    return {
        "name": "load", "models": ["m"], "benchmarks": [],
        "providers": [{"launcher_template": "vllm", "options": options}],
        "load_testing": {"concurrent_users": [1], "modes": [{"name": "load", "input": "hi"}]},
    }


def test_enabling_the_prefix_cache_is_refused_for_an_experiment_with_load_testing(monkeypatch):
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "true")

    response = client.post("/api/v1/experiments", json=_load_body())

    assert response.status_code == 422
    assert "ENABLE_PREFIX_CACHE" in response.text


def test_the_prefix_cache_may_be_enabled_for_an_experiment_without_load_testing(monkeypatch):
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "true")

    response = client.post("/api/v1/experiments", json=_body("k"))

    assert response.status_code == 201


def test_a_malformed_memory_limit_in_the_environment_is_refused_with_its_name(monkeypatch):
    monkeypatch.setenv("MAX_MEMORY", "lots")

    response = client.post("/api/v1/experiments", json=_body("k"))

    assert response.status_code == 422 and "MAX_MEMORY" in response.text


def test_a_forbidden_flag_that_arrives_through_a_variable_is_refused_too(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_ARGS", "--enable-prefix-caching")

    response = client.post("/api/v1/experiments", json=_load_body(extra_args="${BENCHLAB_TEST_ARGS}"))

    assert response.status_code == 422 and "--enable-prefix-caching" in response.text


def test_the_response_carries_the_memory_warnings(monkeypatch):
    monkeypatch.setenv("MAX_MEMORY", "8")
    body = {**_load_body(), "providers": [{"launcher_template": "llamacpp"}]}

    response = client.post("/api/v1/experiments", json=body)

    assert response.status_code == 201
    assert any("llamacpp" in warning and "ignored" in warning for warning in response.json()["warnings"])
