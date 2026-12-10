"""The in-process Hugging Face backend builds lm_eval's comma-separated --model_args."""

import pytest

from infrastructure.providers.base import ProviderConfig, ProviderError
from infrastructure.providers.huggingface_provider import HuggingFaceProvider
from infrastructure.providers.launcher_templates import builtin_templates


def _provider(**options) -> HuggingFaceProvider:
    return HuggingFaceProvider(ProviderConfig(
        name="hf", type="huggingface", options=options, template=builtin_templates()["huggingface"]))


def test_model_args_list_the_model_and_the_known_options():
    args = _provider(device="cpu", dtype="auto", batch_size=4).harness_model_args("org/model")

    assert args == "pretrained=org/model,device=cpu,dtype=auto,batch_size=4"


@pytest.mark.parametrize("options, model", [
    ({"device": "cpu,trust_remote_code=True"}, "org/model"),
    ({"dtype": "auto,pretrained=evil/repo"}, "org/model"),
    ({}, "org/model,trust_remote_code=True"),
])
def test_a_comma_cannot_add_model_args(options, model):
    """Each comma would start another `key=value` that lm_eval reads as its own setting."""
    with pytest.raises(ProviderError, match="comma"):
        _provider(**options).harness_model_args(model)
