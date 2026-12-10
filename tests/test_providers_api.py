"""The providers endpoints describe the built-in launcher templates."""

from __future__ import annotations

import pytest
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.app.main import app
from infrastructure.providers.base import ModelInfo

# The API only answers under local host names (TrustedHostMiddleware).
client = TestClient(app, base_url="http://localhost:8000")


def _schema(name: str) -> dict[str, dict]:
    return {field["key"]: field for field in client.get("/api/v1/providers").json()["schemas"][name]}


def test_every_built_in_template_is_listed_with_its_kind_and_requirements():
    body = client.get("/api/v1/providers").json()

    assert {"vllm", "vllm-docker", "llamacpp", "ollama", "omlx", "magnitude", "openai_compatible"} <= set(
        body["types"]
    )
    assert set(body["schemas"]) == set(body["types"])
    assert body["templates"]["vllm-docker"]["runs_in_docker"] is True
    assert body["templates"]["vllm"]["runs_in_docker"] is False
    assert body["templates"]["openai_compatible"]["kind"] == "external"
    assert body["templates"]["vllm"]["requires"] == ["vllm"]


def test_option_fields_come_from_the_template_options():
    fields = _schema("vllm")

    assert fields["gpu_memory_utilization"]["type"] == "number"
    assert fields["gpu_memory_utilization"]["default"] == 0.9
    assert fields["tensor_parallel_size"]["type"] == "integer"
    assert fields["hf_token"]["type"] == "secret"


def test_the_model_is_chosen_in_the_catalogue_not_as_an_option():
    assert all("model" not in _schema(name) for name in ("vllm", "llamacpp", "ollama", "huggingface"))


def test_an_external_endpoint_needs_its_url():
    fields = _schema("openai_compatible")

    assert fields["endpoint"]["required"] is True
    assert fields["api_key"]["type"] == "secret"


def test_listing_models_of_a_launched_server_is_refused():
    response = client.post("/api/v1/providers/vllm/models", json={})

    assert response.status_code == 400
    assert "catalogue" in response.json()["detail"]


def test_listing_models_of_an_unknown_template_is_a_client_error():
    assert client.post("/api/v1/providers/nope/models", json={}).status_code == 404


def test_an_external_endpoint_lists_its_models():
    class Fake:
        def list_models(self):
            return [ModelInfo(id="gpt", name="gpt")]

    with patch("apps.api.app.api.routes.providers.create_provider", return_value=Fake()) as create:
        response = client.post("/api/v1/providers/openai_compatible/models", json={"endpoint": "http://x/v1"})

    assert response.json()["models"][0]["id"] == "gpt"
    assert create.call_args.args[0].options == {"endpoint": "http://x/v1"}


@pytest.mark.parametrize("endpoint", ["file:///etc/passwd", "ftp://host/v1", "gopher://x", "http://", "/etc/passwd"])
def test_only_http_endpoints_are_probed(endpoint):
    """The probe makes a request from this machine: it must not read local files or speak other protocols."""
    with patch("apps.api.app.api.routes.providers.create_provider") as create:
        response = client.post("/api/v1/providers/openai_compatible/models", json={"endpoint": endpoint})

    assert response.status_code == 400
    assert "http" in response.json()["detail"]
    create.assert_not_called()


def test_the_probe_is_a_post_so_that_a_web_page_cannot_trigger_it_with_a_link_or_an_image():
    assert client.get("/api/v1/providers/openai_compatible/models").status_code == 405
