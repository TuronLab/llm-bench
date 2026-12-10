"""Launcher templates: how to start an OpenAI-compatible server.

A template is a small YAML file (see ``infrastructure/launchers/``) holding the
command that serves one model, with ``{model}`` and other placeholders, plus
what the framework needs to know around it: how the model is downloaded, which
port and API path the server uses and which executables must be installed.

An experiment picks one with ``launcher_template: <name>`` and can only set the
options the template declares: the command that gets run is always the one in
the template's file, never something that arrived inside an experiment. To
benchmark another server, add a YAML file to ``infrastructure/launchers/``.
"""

from __future__ import annotations

import functools
import re
import shlex
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from infrastructure.memory_limit import MECHANISMS, parse_memory_limit
from infrastructure.providers.option_env import expand_options, has_reference

LAUNCHERS_DIR = Path(__file__).resolve().parents[1] / "launchers"
DOCKER_PLACEHOLDER = "{container_name}"

# Options every launcher understands, besides the ones its template declares.
COMMON_OPTIONS = frozenset({
    "extra_args", "max_concurrent_users", "context_length", "ready_timeout_seconds",
    "download_timeout_seconds", "vision_capable", "vision_models", "memory_type",
    "prepare_model", "hf_token", "revision", "memory_limit",
})

# Types of the options every launcher shares; a template's own options are typed by their default.
COMMON_OPTION_TYPES: dict[str, type] = {
    "max_concurrent_users": int,
    "context_length": int,
    "ready_timeout_seconds": float,
    "download_timeout_seconds": float,
    "vision_capable": bool,
    "prepare_model": bool,
    "extra_args": list,
    "vision_models": list,
}
POSITIVE_OPTIONS = frozenset({
    "max_concurrent_users", "context_length", "ready_timeout_seconds", "download_timeout_seconds",
})
# Options that end up as one argument of `docker run`, in a position where a value that
# looks like a flag (--privileged, -v) would be read as one. They must look like what they are.
DOCKER_OPTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "image": re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*"),
    # Docker wants several devices quoted inside the value: "device=0,1".
    "gpus": re.compile(r'all|[0-9]+|device=[A-Za-z0-9_,.:/-]+|"device=[A-Za-z0-9_,.:/-]+"'),
    "shm_size": re.compile(r"[0-9]+(?:[bkmg]b?)?", re.IGNORECASE),
}
_TRUE_WORDS = frozenset({"true", "yes", "on", "1"})
_FALSE_WORDS = frozenset({"false", "no", "off", "0"})

DownloadStrategy = Literal["none", "huggingface", "gguf", "omlx", "ollama", "command"]


class DockerBuild(BaseModel):
    """A bundled Dockerfile to build when the template's image is missing."""

    model_config = ConfigDict(extra="forbid")

    image: str
    dockerfile: str


class LauncherTemplate(BaseModel):
    """Everything needed to start, reach and measure one kind of server."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    kind: Literal["server", "external", "harness"] = Field(
        default="server",
        description="server: started by this framework; external: an endpoint that is already "
        "running; harness: evaluated in-process by lm-evaluation-harness",
    )
    description: str = ""
    command: Optional[str] = Field(default=None, description="Command that serves one model")
    env: dict[str, Optional[str]] = Field(
        default_factory=dict,
        description="Environment variables; null removes an inherited one",
    )
    port: Optional[int] = Field(
        default=None, ge=1, le=65535,
        description="Fixed port for servers that cannot choose one; otherwise a free port is used",
    )
    base_path: str = "/v1"
    health_path: Optional[str] = Field(
        default=None, description="Path polled for readiness; defaults to <base_path>/models"
    )
    multi_model: bool = Field(
        default=False, description="One running server serves every model of the experiment"
    )
    serving: Optional[str] = Field(
        default=None, description="Flag family that implements MAX_CONCURRENT_USERS and friends"
    )
    download: DownloadStrategy = "none"
    download_command: Optional[str] = None
    requires: list[str] = Field(default_factory=list)
    install_hint: str = ""
    docker_build: Optional[DockerBuild] = None
    vision_probe: Optional[Literal["ollama"]] = None
    version_command: Optional[str] = None
    version_package: Optional[str] = None
    ready_timeout_seconds: float = Field(default=1800, gt=0)
    options: dict[str, Any] = Field(default_factory=dict)
    memory_limit: Optional[str] = Field(
        default=None,
        description="How the common memory cap (MAX_MEMORY / memory_limit) reaches this server: "
        "vllm, vllm_mlx, omlx or docker (see infrastructure/memory_limit.py)",
    )
    memory_limit_unsupported: Optional[str] = Field(
        default=None, description="Why this server cannot be capped; the limit is ignored with this warning",
    )

    @field_validator("command", "download_command", "version_command")
    @classmethod
    def command_must_be_parseable(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            shlex.split(value)
        return value

    @model_validator(mode="after")
    def check_consistency(self) -> "LauncherTemplate":
        if self.kind == "server" and not self.command:
            raise ValueError(f"Launcher '{self.name}' needs a command")
        if self.download == "command" and not self.download_command:
            raise ValueError(f"Launcher '{self.name}' uses download: command and needs a download_command")
        self._check_memory_declaration()
        return self

    def _check_memory_declaration(self) -> None:
        if self.memory_limit is not None and self.memory_limit_unsupported is not None:
            raise ValueError(f"Launcher '{self.name}' declares either memory_limit or memory_limit_unsupported, not both")
        if self.memory_limit is None:
            return
        if self.memory_limit not in MECHANISMS:
            raise ValueError(
                f"Launcher '{self.name}': unknown memory_limit mechanism {self.memory_limit!r} "
                f"(one of {', '.join(MECHANISMS)})"
            )
        needed = "{gpu_memory_utilization}" if self.memory_limit == "vllm" else "{memory_flags}"
        if needed not in (self.command or ""):
            raise ValueError(
                f"Launcher '{self.name}' caps memory with '{self.memory_limit}', so its command must use {needed}"
            )

    @property
    def is_docker(self) -> bool:
        """A command that names its container is a ``docker run`` launch."""
        return bool(self.command) and DOCKER_PLACEHOLDER in (self.command or "")

    @property
    def health(self) -> str:
        return self.health_path or f"{self.base_path.rstrip('/')}/models"


@functools.lru_cache(maxsize=1)
def builtin_templates() -> dict[str, LauncherTemplate]:
    """The templates shipped in ``infrastructure/launchers``, by name. Treat as read-only."""
    templates: dict[str, LauncherTemplate] = {}
    for path in sorted(LAUNCHERS_DIR.glob("*.yaml")):
        try:
            template = LauncherTemplate(**yaml.safe_load(path.read_text(encoding="utf-8")))
        except (ValidationError, TypeError, yaml.YAMLError) as exc:
            raise ValueError(f"Invalid launcher template {path.name}: {exc}") from exc
        if template.name in templates:
            raise ValueError(f"Launcher template '{template.name}' is defined twice")
        templates[template.name] = template
    return templates


def available_template_names() -> list[str]:
    return sorted(builtin_templates())


def resolve_template(launcher_template: str) -> LauncherTemplate:
    """A copy of the shipped template called ``launcher_template``."""
    builtin = builtin_templates().get(launcher_template)
    if builtin is None:
        raise ValueError(
            f"Unknown launcher_template '{launcher_template}'. "
            f"Available: {', '.join(available_template_names())}"
        )
    return builtin.model_copy(deep=True)


def memory_support(template: LauncherTemplate) -> tuple[Optional[str], Optional[str]]:
    """``(mechanism, None)`` when the template can cap memory, else ``(None, why not)``."""
    if template.memory_limit:
        return template.memory_limit, None
    if template.memory_limit_unsupported:
        return None, template.memory_limit_unsupported
    if template.kind == "external":
        return None, "a remote endpoint's memory cannot be capped from here"
    if template.kind == "harness":
        return None, "it runs inside the harness process, not as a server that can be capped"
    return None, f"launcher '{template.name}' does not say how to cap memory"


def validate_options(template: LauncherTemplate, options: Mapping[str, Any]) -> None:
    """Reject an option the launcher does not declare (a typo, or a flag that is not meant to be free-form)."""
    valid = set(template.options) | COMMON_OPTIONS
    unknown = sorted(set(options) - valid)
    if unknown:
        raise ValueError(
            f"Unknown option(s) {', '.join(unknown)} for launcher '{template.name}'. "
            f"Valid options: {', '.join(sorted(valid))}"
        )
    if template.memory_limit == "vllm" and options.get("memory_limit") and options.get("gpu_memory_utilization"):
        raise ValueError(
            f"Launcher '{template.name}': set memory_limit or gpu_memory_utilization, not both "
            "(memory_limit becomes gpu_memory_utilization)"
        )


def normalize_options(
    template: LauncherTemplate, options: Mapping[str, Any], *, resolved: bool = False
) -> dict[str, Any]:
    """Give every option the type its launcher expects, or say which one is wrong.

    Options reach the API as YAML or as the dashboard's form, which sends every
    value as a string and an empty string for a blank field. A blank option is
    dropped (the template's default applies); ``None`` is kept because it
    explicitly drops the flag in front of its placeholder. A numeric, boolean or
    list option is converted to the type of the template's default (or of the
    shared option of the same name). Only a list option may hold a list: a list
    expands into several arguments, so any other option holding one could add
    flags to the command. A value that still holds a ``${VAR}`` reference is left
    as it is, because it cannot be checked until ``resolve_options`` reads the
    variable. ``resolved`` says the references have already been read, so whatever
    ``${...}`` is left in a value is plain text and is checked like the rest.
    """
    normalized: dict[str, Any] = {}
    for key, value in options.items():
        if isinstance(value, str) and not value.strip():
            continue
        kind = _expected_type(template, key)
        try:
            unchecked = value is None or (not resolved and has_reference(value))
            normalized[key] = value if unchecked else _convert(template, key, value, kind)
        except ValueError as exc:
            raise ValueError(f"Option '{key}' of launcher '{template.name}': {exc}") from exc
    return normalized


def _convert(template: LauncherTemplate, key: str, value: Any, kind: Optional[type]) -> Any:
    if key == "memory_limit":
        if isinstance(value, (list, tuple, dict)):
            raise ValueError(f"expected a single value, got a {type(value).__name__}")
        return parse_memory_limit(value).text
    if kind is list:
        return _coerce(key, value, kind)
    if isinstance(value, (list, tuple, dict)):
        raise ValueError(f"expected a single value, got a {type(value).__name__}")
    converted = value if kind is None else _coerce(key, value, kind)
    _check_docker_option(template, key, converted)
    return converted


def _check_docker_option(template: LauncherTemplate, key: str, value: Any) -> None:
    pattern = DOCKER_OPTION_PATTERNS.get(key)
    if pattern is None:
        return
    if isinstance(value, bool) or not pattern.fullmatch(str(value)):
        raise ValueError(f"{value!r} is not a valid {key} (it must not look like a flag or hold spaces)")
    shipped = template.options.get(key)
    if key == "image" and isinstance(shipped, str) and _image_repository(str(value)) != _image_repository(shipped):
        raise ValueError(
            f"{value!r} is not a version of the image this launcher ships: an experiment chooses the "
            f"tag or digest, not the repository ({_image_repository(shipped)!r}). To run another "
            "image, put it in a launcher file of its own"
        )


def _image_repository(image: str) -> str:
    """``org/name`` of ``org/name:tag`` or ``org/name@sha256:...`` (a registry port is not a tag)."""
    name = image.split("@", 1)[0]
    head, slash, tail = name.rpartition("/")
    return f"{head}{slash}{tail.split(':', 1)[0]}"


def resolve_options(
    template: LauncherTemplate, options: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None
) -> dict[str, Any]:
    """The options a server is launched with: ``${VAR}`` references read, values converted.

    Raises ``EnvironmentReferenceError`` (a ``ValueError``) when a variable is unset
    or empty. A value that came from the environment is never quoted in an error: it
    may be a key.
    """
    expanded = expand_options(options, environ)
    resolved: dict[str, Any] = {}
    for key, value in expanded.items():
        try:
            resolved.update(normalize_options(template, {key: value}, resolved=True))
        except ValueError as exc:
            if not has_reference(options[key]):
                raise
            raise ValueError(_without_values(str(exc), value)) from None
    return resolved


def _without_values(message: str, value: Any) -> str:
    """``message`` with every text of ``value`` (and its repr) replaced by ``***``."""
    texts = [text for text in _flatten(value) if text]
    for text in sorted({repr(value), *texts, *map(repr, texts)}, key=len, reverse=True):
        message = message.replace(text, "***")
    return message


def _flatten(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _flatten(item)]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _flatten(item)]
    return [str(value)]


def _expected_type(template: LauncherTemplate, key: str) -> Optional[type]:
    if key in COMMON_OPTION_TYPES:
        return COMMON_OPTION_TYPES[key]
    default = template.options.get(key)
    return type(default) if isinstance(default, (bool, int, float, list)) else None


def _coerce(key: str, value: Any, kind: type) -> Any:
    if kind is bool:
        converted = _to_bool(value)
    elif kind is int:
        converted = _to_int(value)
    elif kind is float:
        converted = _to_float(value)
    else:
        return _to_string_list(value)
    if key in POSITIVE_OPTIONS and converted <= 0:
        raise ValueError(f"must be greater than zero, got {value!r}")
    return converted


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    raise ValueError(f"expected true or false, got {value!r}")


def _to_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"expected a whole number, got {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"expected a whole number, got {value!r}") from None
    if not number.is_integer():
        raise ValueError(f"expected a whole number, got {value!r}")
    return int(number)


def _to_float(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"expected a number, got {value!r}")
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"expected a number, got {value!r}") from None


def _to_string_list(value: Any) -> list[str]:
    """A list of plain strings; a single string is split the way a shell would."""
    if isinstance(value, str):
        try:
            return shlex.split(value)
        except ValueError as exc:
            raise ValueError(f"cannot split {value!r} into arguments ({exc})") from None
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"expected a list of strings, got {value!r}")
    if any(isinstance(item, (bool, list, tuple, dict)) or item is None for item in value):
        raise ValueError(f"expected a list of strings, got {value!r}")
    return [str(item) for item in value]
