"""Endpoints exposing the launcher templates and live model listings of external endpoints."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Body, HTTPException

from infrastructure.providers.base import ProviderConfig, ProviderError
from infrastructure.providers.launcher_templates import LauncherTemplate, builtin_templates
from infrastructure.providers.option_env import SECRET_OPTIONS, EnvironmentReferenceError, expand_options
from infrastructure.providers.registry import available_provider_types, create_provider

logger = logging.getLogger("benchlab.api.providers")
router = APIRouter(prefix="/providers", tags=["providers"])

# The model is chosen in the experiment's catalogue, never as a provider option.
_CATALOGUE_OPTIONS = frozenset({"model", "model_path"})
# Options only an external endpoint cannot work without.
_REQUIRED_OPTIONS = {"external": frozenset({"endpoint"})}


def _field_type(key: str, default: Any) -> str:
    if key in SECRET_OPTIONS:
        return "secret"
    if isinstance(default, bool):
        return "boolean"
    if isinstance(default, int):
        return "integer"
    if isinstance(default, float):
        return "number"
    return "string"


def option_schema(template: LauncherTemplate) -> list[dict[str, Any]]:
    """The form fields the experiment wizard shows for ``template``, from its declared options.

    Declared options with no default (``null``) are optional unless an external
    endpoint cannot work without them.
    """
    required = _REQUIRED_OPTIONS.get(template.kind, frozenset())
    fields = []
    for key, default in template.options.items():
        if key in _CATALOGUE_OPTIONS:
            continue
        field: dict[str, Any] = {"key": key, "label": key.replace("_", " ").capitalize(),
                                 "type": _field_type(key, default)}
        if default is not None:
            field["default"] = default
        if key in required:
            field["required"] = True
        fields.append(field)
    return fields


def _template_summary(template: LauncherTemplate) -> dict[str, Any]:
    return {
        "kind": template.kind,
        "description": template.description,
        "runs_in_docker": template.is_docker,
        "multi_model": template.multi_model,
        "requires": list(template.requires),
        "install_hint": template.install_hint,
    }


@router.get("")
def list_providers():
    templates = builtin_templates()
    names = available_provider_types()
    return {
        "types": names,
        "schemas": {name: option_schema(templates[name]) for name in names},
        "templates": {name: _template_summary(templates[name]) for name in names},
    }


@router.post("/{provider_type}/models")
def list_models(provider_type: str, body: dict[str, Any] = Body(default_factory=dict), name: str = "probe"):
    """
    Probe an external OpenAI-compatible endpoint for the models it serves.

    Launched servers (vLLM, llama.cpp, Ollama, ...) start only when an
    experiment runs, so there is nothing to list ahead of time: their models
    come from the experiment's catalogue.

    The connection options (endpoint, api_key, ...) are the JSON body and are
    forwarded into the provider's options; a ${VAR} in one is read from the
    environment of the API. It is a POST, not a GET, because it sends that key
    to the endpoint it is given: a web page of another site must not be able to
    trigger it by embedding a link.
    """
    template = builtin_templates().get(provider_type)
    if template is None:
        raise HTTPException(status_code=404, detail=f"Unknown launcher template '{provider_type}'")
    if template.kind != "external":
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{provider_type}' starts its own server when the experiment runs, so there is "
                "nothing to list ahead of time. Name the models in the experiment's catalogue."
            ),
        )
    try:
        options = expand_options(body)
    except EnvironmentReferenceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    endpoint = urlparse(str(options.get("endpoint", "")))
    if "endpoint" in options and (endpoint.scheme not in ("http", "https") or not endpoint.netloc):
        # The probe makes a request from this machine: nothing but http(s) to a host.
        raise HTTPException(status_code=400, detail="The endpoint must be an http:// or https:// URL")
    try:
        provider = create_provider(ProviderConfig(name=name, type=provider_type, options=options))
        return {"models": [m.__dict__ for m in provider.list_models()]}
    except (ProviderError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
