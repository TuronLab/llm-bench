"""Turns a launcher template's command and environment into a concrete launch.

Command templates are split into arguments *before* placeholders are filled in,
so a value containing spaces (a model path, say) always stays one argument and
nothing is ever passed through a shell.

Placeholders are written ``{name}``. Only a bare ``{identifier}`` is a
placeholder; any other braces (JSON arguments, for example) are left alone.

* A list value expands into several arguments (an empty list into none).
* An option left unset (``None``) drops the flag in front of it as well, so
  ``--threads {threads}`` vanishes when ``threads`` is not configured.
* Placeholders that name the model, its location or the endpoint are never
  dropped silently: leaving one unset is an error.
"""

from __future__ import annotations

import dataclasses
import os
import re
import shlex
from typing import Any, Mapping, Optional

from infrastructure.providers.launcher_templates import LauncherTemplate
from infrastructure.memory_limit import MemoryPlan
from infrastructure.serving import serving_flags

LOCAL_HOST = "127.0.0.1"

# Placeholders whose value must exist: dropping the flag in front of them
# would start the server on the wrong model or the wrong port.
REQUIRED_PLACEHOLDERS = frozenset(
    {"model", "model_path", "snapshot_dir", "port", "host", "container_name", "models_dir", "hf_cache"}
)

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_WHOLE_PLACEHOLDER = re.compile(r"\{(\w+)\}")


class LaunchRenderError(ValueError):
    """A launcher command or environment could not be filled in."""


@dataclasses.dataclass(frozen=True)
class EnvChanges:
    """Changes applied on top of the orchestrator's own environment."""

    set: dict[str, str]
    unset: list[str]


@dataclasses.dataclass(frozen=True)
class LaunchPlan:
    argv: list[str]
    env: EnvChanges
    port: int
    container_name: Optional[str]


def _lookup(name: str, values: Mapping[str, Any]) -> Any:
    if name not in values:
        raise LaunchRenderError(
            f"Unknown placeholder {{{name}}}. Available: {', '.join(sorted(values))}"
        )
    return values[name]


def _unset_error(name: str) -> LaunchRenderError:
    return LaunchRenderError(
        f"Placeholder {{{name}}} has no value: set it under the provider's options"
    )


def render_command(command: str, values: Mapping[str, Any]) -> list[str]:
    """Split ``command`` into arguments and fill in its placeholders."""
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        raise LaunchRenderError(f"Cannot parse launcher command: {exc}") from exc
    if not tokens:
        raise LaunchRenderError("Launcher command is empty")
    argv: list[str] = []
    for token in tokens:
        whole = _WHOLE_PLACEHOLDER.fullmatch(token)
        if whole:
            _append_placeholder(argv, whole.group(1), values)
        else:
            _append_composite(argv, token, values)
    return argv


def _append_placeholder(argv: list[str], name: str, values: Mapping[str, Any]) -> None:
    value = _lookup(name, values)
    if value is None:
        if name in REQUIRED_PLACEHOLDERS or not argv or not argv[-1].startswith("-"):
            raise _unset_error(name)
        argv.pop()  # the optional flag that this value belonged to
        return
    if isinstance(value, (list, tuple)):
        argv.extend(str(item) for item in value)
    else:
        argv.append(str(value))


def _append_composite(argv: list[str], token: str, values: Mapping[str, Any]) -> None:
    missing: list[str] = []

    def fill(match: re.Match[str]) -> str:
        value = _lookup(match.group(1), values)
        if value is None:
            missing.append(match.group(1))
            return ""
        if isinstance(value, (list, tuple)):
            raise LaunchRenderError(
                f"Placeholder {{{match.group(1)}}} is a list and must be a whole argument"
            )
        return str(value)

    rendered = _PLACEHOLDER.sub(fill, token)
    if not missing:
        argv.append(rendered)
    elif token.startswith("-") and "=" in token and not set(missing) & REQUIRED_PLACEHOLDERS:
        return  # an optional inline flag such as --revision={revision}
    else:
        raise _unset_error(missing[0])


def render_env(env: Mapping[str, Optional[str]], values: Mapping[str, Any]) -> EnvChanges:
    """Fill in the environment. ``null`` removes a variable; an unset placeholder skips it."""
    to_set: dict[str, str] = {}
    unset: list[str] = []
    for key, template in env.items():
        if template is None:
            unset.append(key)
            continue
        skipped = False

        def fill(match: re.Match[str]) -> str:
            nonlocal skipped
            value = _lookup(match.group(1), values)
            if value is None:
                skipped = True
                return ""
            return str(value)

        rendered = _PLACEHOLDER.sub(fill, template)
        if not skipped:
            to_set[key] = rendered
    return EnvChanges(set=to_set, unset=unset)


def model_values(model_path: str) -> dict[str, Any]:
    """Placeholders that give a container access to a model stored on this machine.

    An absolute path has its parent directory mounted read-only at ``/models``;
    a hub identifier needs no mount and is passed through unchanged.
    """
    if os.path.isabs(model_path):
        parent, name = os.path.split(model_path.rstrip("/"))
        return {"model_mount": ["-v", f"{parent}:/models:ro"], "container_model": f"/models/{name}"}
    return {"model_mount": [], "container_model": model_path}


def build_values(
    template: LauncherTemplate,
    options: Mapping[str, Any],
    *,
    model: Optional[str],
    port: int,
    container_name: Optional[str],
    models_dir: str,
    users: Optional[int],
    prefix_cache: bool,
    context_length: Optional[int],
    model_path: Optional[str] = None,
    snapshot_dir: Optional[str] = None,
    host: str = LOCAL_HOST,
    memory: Optional[MemoryPlan] = None,
) -> dict[str, Any]:
    """Every placeholder a template's command, environment or download command may use.

    ``model`` is ``None`` for servers shared by several models: a command that
    names ``{model}`` then fails with a clear message instead of serving nothing.
    """
    resolved_path = model_path or model
    return {
        **template.options,
        **options,
        **(memory.options if memory else {}),
        "memory_flags": list(memory.flags) if memory else [],
        "model": model,
        "model_path": resolved_path,
        "snapshot_dir": snapshot_dir,
        "port": port,
        "host": host,
        "container_name": container_name,
        "models_dir": models_dir,
        "hf_cache": f"{models_dir}/huggingface",
        "users": users,
        "context_length": context_length,
        "serving_flags": serving_flags(template.serving, users, prefix_cache, context_length),
        **(model_values(resolved_path) if resolved_path
           else {"model_mount": [], "container_model": None}),
    }


def plan_launch(template: LauncherTemplate, options: Mapping[str, Any], **kwargs: Any) -> LaunchPlan:
    """Build the argument list and environment that start the server.

    Keyword arguments are those of ``build_values``.
    """
    if not template.command:
        raise LaunchRenderError(f"Launcher '{template.name}' has no command to run")
    values = build_values(template, options, **kwargs)
    argv = render_command(template.command, values)
    argv.extend(str(arg) for arg in options.get("extra_args", []))
    return LaunchPlan(
        argv=argv, env=render_env(template.env, values), port=values["port"],
        container_name=values["container_name"],
    )
