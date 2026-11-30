"""Concurrency and prefix-cache flags on the Docker-managed providers."""

from unittest.mock import Mock

import pytest

from infrastructure.providers import freetoken_provider, llamacpp_provider, vllm_provider
from infrastructure.providers.base import ProviderConfig, ProviderError
from infrastructure.providers.freetoken_provider import FreeTokenProvider
from infrastructure.providers.llamacpp_provider import LlamaCppProvider
from infrastructure.providers.vllm_provider import VLLMProvider


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch):
    """No Docker daemon and no ambient serving settings."""
    monkeypatch.delenv("MAX_CONCURRENT_USERS", raising=False)
    monkeypatch.delenv("ENABLE_PREFIX_CACHE", raising=False)
    monkeypatch.delenv("MAX_CONTEXT_LENGTH", raising=False)
    for module in (freetoken_provider, llamacpp_provider, vllm_provider):
        monkeypatch.setattr(module, "DockerContainerRuntime", Mock)


def _launch(provider):
    provider.start()
    runtime = getattr(provider, "_runtime", None) or provider._docker
    return runtime.run.call_args.kwargs["command"]


def _llamacpp(**options):
    return LlamaCppProvider(ProviderConfig(name="t", type="llamacpp",
                                           options={"model_path": "/m/model.gguf", **options}))


def _vllm(**options):
    return VLLMProvider(ProviderConfig(name="t", type="vllm", options={"model": "org/m", **options}))


def _freetoken(**options):
    return FreeTokenProvider(ProviderConfig(name="t", type="freetoken", options={"model": "org/m", **options}))


def test_llamacpp_defaults_disable_the_prompt_cache_without_changing_concurrency():
    provider = _llamacpp()
    command = _launch(provider)
    assert command[command.index("--ctx-size") + 1] == "4096"
    assert "-np" not in command
    assert command[-3:] == ["--no-cache-prompt", "-cram", "0"]
    assert provider.serving_info == {"max_concurrent_users": "provider default",
                                     "max_context_length": 4096, "prefix_cache": "disabled"}


def test_llamacpp_serves_every_user_with_its_own_context(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "50")
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "true")
    provider = _llamacpp(context_length=2048)
    command = _launch(provider)
    assert command[command.index("--ctx-size") + 1] == str(2048 * 50)
    assert command[command.index("-np") + 1] == "50"
    assert "-kvu" in command
    assert "--no-cache-prompt" not in command
    assert provider.serving_info == {"max_concurrent_users": 50,
                                     "max_context_length": 2048, "prefix_cache": "enabled"}


def test_vllm_sets_sequences_and_disables_prefix_caching(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "64")
    command = _launch(_vllm(extra_args=["--max-model-len", "65536"]))
    assert command[command.index("--max-num-seqs") + 1] == "64"
    assert "--no-enable-prefix-caching" in command
    assert command[-2:] == ["--max-model-len", "65536"]


def test_vllm_can_enable_prefix_caching(monkeypatch):
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "1")
    command = _launch(_vllm())
    assert "--enable-prefix-caching" in command
    assert "--max-num-seqs" not in command


def test_freetoken_container_uses_the_environment_over_its_option(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "50")
    command = _launch(_freetoken(max_running_requests=4))
    assert command[command.index("--max-running-requests") + 1] == "50"
    assert command[command.index("--cache-type") + 1] == "naive"


def test_freetoken_keeps_its_option_when_the_environment_is_unset():
    provider = _freetoken(max_running_requests=4)
    command = _launch(provider)
    assert command[command.index("--max-running-requests") + 1] == "4"
    assert provider.serving_info["max_concurrent_users"] == 4


def test_freetoken_native_process_gets_the_same_flags(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "50")
    popen = Mock()
    monkeypatch.setattr(freetoken_provider.subprocess, "Popen", popen)
    provider = _freetoken(runtime="native")
    provider.start()
    command = popen.call_args.args[0]
    assert command[command.index("--max-running-requests") + 1] == "50"
    assert command[command.index("--cache-type") + 1] == "naive"


def test_invalid_environment_fails_before_launching_anything(monkeypatch):
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "maybe")
    provider = _vllm()
    with pytest.raises(ProviderError, match="ENABLE_PREFIX_CACHE"):
        provider.start()
    provider._runtime.run.assert_not_called()


def test_llamacpp_context_variable_overrides_the_option(monkeypatch):
    monkeypatch.setenv("MAX_CONTEXT_LENGTH", "8192")
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "4")
    provider = _llamacpp(context_length=2048)
    command = _launch(provider)
    assert command[command.index("--ctx-size") + 1] == str(8192 * 4)
    assert provider.serving_info["max_context_length"] == 8192


def test_vllm_limits_the_context_window(monkeypatch):
    monkeypatch.setenv("MAX_CONTEXT_LENGTH", "65536")
    provider = _vllm()
    command = _launch(provider)
    assert command[command.index("--max-model-len") + 1] == "65536"
    assert provider.serving_info["max_context_length"] == 65536


def test_vllm_does_not_limit_the_context_by_default():
    provider = _vllm()
    assert "--max-model-len" not in _launch(provider)
    assert provider.serving_info["max_context_length"] == "provider default"


def test_freetoken_context_variable_overrides_its_option(monkeypatch):
    monkeypatch.setenv("MAX_CONTEXT_LENGTH", "32768")
    command = _launch(_freetoken(max_seq_len_override=4096))
    assert command[command.index("--max-seq-len-override") + 1] == "32768"
    assert command.count("--max-seq-len-override") == 1


def test_freetoken_keeps_its_context_option_when_the_variable_is_unset():
    provider = _freetoken(max_seq_len_override=4096)
    command = _launch(provider)
    assert command[command.index("--max-seq-len-override") + 1] == "4096"
    assert provider.serving_info["max_context_length"] == 4096


def test_invalid_context_variable_fails_before_launching(monkeypatch):
    monkeypatch.setenv("MAX_CONTEXT_LENGTH", "64k")
    provider = _vllm()
    with pytest.raises(ProviderError, match="MAX_CONTEXT_LENGTH"):
        provider.start()
    provider._runtime.run.assert_not_called()
