from infrastructure.providers.base import Provider, ProviderConfig
from infrastructure.providers.vllm_provider import VLLMProvider


def test_vllm_readiness_timeout_can_be_extended(monkeypatch):
    monkeypatch.setattr("infrastructure.providers.vllm_provider.DockerContainerRuntime", lambda: None)
    observed = []
    monkeypatch.setattr(Provider, "wait_until_ready", lambda self, timeout, poll_interval: observed.append(timeout))
    provider = VLLMProvider(ProviderConfig(
        name="test", type="vllm", options={"model": "example", "ready_timeout_seconds": 7200}
    ))

    provider.wait_until_ready()

    assert observed == [7200]
