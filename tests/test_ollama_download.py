from contextlib import contextmanager

import httpx
import pytest

from infrastructure.providers.base import ProviderConfig, ProviderError
from infrastructure.providers.ollama_provider import OllamaProvider


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('{"status":"downloading","completed":1,"total":2}\n{"status":"success"}\n', None),
        ('{"status":"downloading"}\n{"error":"disk full"}\n', "disk full"),
        ('{"status":"downloading","completed":1,"total":2}\n', "before reporting success"),
    ],
)
def test_ollama_requires_successful_completed_download(monkeypatch, body, error):
    @contextmanager
    def stream(*args, **kwargs):
        yield httpx.Response(200, text=body, request=httpx.Request("POST", "http://ollama/api/pull"))

    monkeypatch.setattr(httpx, "stream", stream)
    provider = OllamaProvider(ProviderConfig(
        name="ollama", type="ollama", options={"manage": False, "pull_models": ["model:tag"]}
    ))
    if error:
        with pytest.raises(ProviderError, match=error):
            provider.pull_configured_models()
    else:
        provider.pull_configured_models()


def test_managed_ollama_warms_model_before_measurement(monkeypatch):
    calls = []
    monkeypatch.setattr("infrastructure.providers.ollama_provider.DockerContainerRuntime", lambda: None)

    def post(url, json, timeout):
        calls.append((url, json, timeout))
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    provider = OllamaProvider(ProviderConfig(
        name="ollama", type="ollama", options={"ready_timeout_seconds": 3600}
    ))
    provider.warmup_model("model:tag")
    assert calls[0][1]["model"] == "model:tag"
    assert calls[0][1]["max_tokens"] == 1
    assert calls[0][2] == 3600
