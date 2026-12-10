"""The --model_args string handed to lm_eval is recorded in results and logs: it must hold no key."""

import pytest

from infrastructure.providers.base import ProviderConfig, ProviderError
from infrastructure.providers.launcher_templates import builtin_templates
from infrastructure.providers.openai_compatible_provider import OpenAICompatibleProvider


def _provider(**options) -> OpenAICompatibleProvider:
    options = {"endpoint": "http://x/v1", **options}
    return OpenAICompatibleProvider(ProviderConfig(
        name="p", type="openai_compatible", options=options, template=builtin_templates()["openai_compatible"]))


def test_the_model_args_name_the_endpoint_and_the_model():
    args = _provider().harness_model_args("gpt-x")

    assert args.startswith("model=gpt-x,base_url=http://x/v1/chat/completions")


def test_the_key_is_not_part_of_the_model_args():
    """lm_eval reads the key from OPENAI_API_KEY (which the runner sets); in --model_args it would be
    copied into the result's config, the stored raw output and the log."""
    args = _provider(api_key="sk-live-123456").harness_model_args("gpt-x")

    assert "sk-live" not in args
    assert "api_key" not in args


@pytest.mark.parametrize("model, options", [
    ("m,tokenizer_backend=huggingface,tokenizer=evil/repo,trust_remote_code=True", {}),
    ("m", {"endpoint": "http://x/v1,trust_remote_code=True"}),
])
def test_a_comma_cannot_add_model_args(model, options):
    with pytest.raises(ProviderError, match="comma"):
        _provider(**options).harness_model_args(model)


def test_a_remote_endpoint_records_that_its_cache_and_limits_are_not_ours_to_set():
    info = _provider().serving_info

    assert info["prefix_cache"].startswith("not configurable")
    assert info["max_concurrent_users"].startswith("not configurable")
