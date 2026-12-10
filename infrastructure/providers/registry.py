"""
Maps a provider's launcher template to the class that runs it.

Every server this framework starts is a `LauncherProvider` configured by a
YAML template in `infrastructure/launchers/`, so adding one needs no code.
Two kinds of template are not launched: `external` (an endpoint that is
already running) and `harness` (evaluated in-process by lm-evaluation-harness).
"""

from __future__ import annotations

from infrastructure.providers.base import Provider, ProviderConfig
from infrastructure.providers.huggingface_provider import HuggingFaceProvider
from infrastructure.providers.launcher_provider import LauncherProvider
from infrastructure.providers.launcher_templates import available_template_names, builtin_templates
from infrastructure.providers.openai_compatible_provider import OpenAICompatibleProvider


def available_provider_types() -> list[str]:
    return available_template_names()


def create_provider(config: ProviderConfig) -> Provider:
    template = config.template or builtin_templates().get(config.type)
    if template is None:
        raise ValueError(
            f"Unknown launcher template '{config.type}'. Available: {', '.join(available_provider_types())}"
        )
    if template.kind == "external":
        return OpenAICompatibleProvider(config)
    if template.kind == "harness":
        return HuggingFaceProvider(config)
    return LauncherProvider(config)
