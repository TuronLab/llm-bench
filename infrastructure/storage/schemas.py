"""
Core data models shared by the API application, execution core, and CLI.
Centralizing them in infrastructure keeps the other layers independent and
avoids circular imports.
"""

from __future__ import annotations

import enum
import difflib
import re
import shlex
import uuid
from datetime import datetime
from typing import Annotated, Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from infrastructure.memory_limit import memory_limit_from_env, parse_memory_limit
from infrastructure.providers.launcher_templates import (
    LauncherTemplate,
    available_template_names,
    memory_support,
    normalize_options,
    resolve_template,
    validate_options,
)
from infrastructure.providers.option_env import has_reference
from infrastructure.serving import forbidden_load_test_flags, literal_extra_args


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


class ExecutionMode(str, enum.Enum):
    SEQUENTIAL = "sequential"
    PARALLEL = "parallel"


class JobStatus(str, enum.Enum):
    PENDING = "pending"
    STARTING_PROVIDER = "starting_provider"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ExperimentStatus(str, enum.Enum):
    DRAFT = "draft"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ExecutionConfig(BaseModel):
    mode: ExecutionMode = ExecutionMode.SEQUENTIAL
    workers: int = Field(default=1, ge=1, description="Parallel workers, ignored in sequential mode")


class ProviderSpec(BaseModel):
    """A server to benchmark: a launcher template and the options it declares."""

    model_config = ConfigDict(extra="forbid")

    launcher_template: str = Field(
        description="Launcher to run, e.g. 'vllm', 'llamacpp', 'ollama-docker', 'omlx', 'magnitude': "
        "the name of a file in infrastructure/launchers/. It is also the name shown in the results' "
        "provider column.",
    )
    name: Optional[str] = Field(
        default=None,
        description="Instance name, to run the same launcher twice with different options; "
        "defaults to the launcher template.",
    )
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Options the launcher declares. A value may refer to an environment variable "
        "of the API as ${NAME} (or ${NAME:-default}), which keeps keys out of the stored experiment.",
    )
    supports_concurrency: bool = False

    @model_validator(mode="after")
    def check_launcher(self) -> "ProviderSpec":
        template = self.resolve_template()
        validate_options(template, self.options)
        # Pydantic discards a copy returned from here, and the instance is still
        # being built, so nobody else holds it yet: set the converted options on it.
        self.options = normalize_options(template, self.options)
        return self

    def resolve_template(self) -> LauncherTemplate:
        """The launcher template this provider runs."""
        return resolve_template(self.launcher_template)

    @property
    def key(self) -> str:
        """The launcher this entry runs; stored as the result's provider and used to pick a model's identifier."""
        return self.launcher_template

    @property
    def instance_name(self) -> str:
        return self.name or self.launcher_template


def _not_a_flag(value: str, what: str) -> str:
    """Models are handed to commands as arguments: one that looks like a flag would be read as one."""
    if not value.strip():
        raise ValueError(f"{what} cannot be blank")
    if value.startswith("-"):
        raise ValueError(f"{what} cannot start with '-' ({value!r})")
    return value


class ModelSpec(BaseModel):
    """A model under test, and what each launcher must be told to serve it.

    A bare string is a model served under that same name by every launcher. A
    catalogue entry names what each launcher serves (a Hugging Face id for
    vLLM, a GGUF reference for llama.cpp, a tag for Ollama, ...); launchers it
    does not mention simply skip the model.
    """

    name: str = Field(min_length=1)
    serve: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def from_plain_name(cls, values: Any) -> Any:
        return {"name": values} if isinstance(values, str) else values

    @field_validator("name")
    @classmethod
    def name_is_not_a_flag(cls, name: str) -> str:
        return _not_a_flag(name, "A model name")

    @field_validator("serve")
    @classmethod
    def identifiers_are_not_flags(cls, serve: dict[str, str]) -> dict[str, str]:
        return {launcher: _not_a_flag(identifier, f"The identifier for '{launcher}'")
                for launcher, identifier in serve.items()}

    @model_serializer
    def serialize(self) -> Any:
        return {"name": self.name, "serve": dict(self.serve)} if self.serve else self.name

    def identifier_for(self, launcher: str) -> Optional[str]:
        """What ``launcher`` is told to serve, or ``None`` if it cannot serve this model."""
        return self.serve.get(launcher) if self.serve else self.name


class LoadTestingConfig(BaseModel):
    """Load-test settings. Every mode and concurrency level becomes one job per provider and model."""

    concurrent_users: list[Annotated[int, Field(ge=1)]] = Field(
        ..., min_length=1, description="Concurrent users to test"
    )
    modes: list["LoadTestingModeConfig"] = Field(default_factory=list)
    max_output_tokens: int = Field(
        default=128, ge=1,
        description="max_tokens of each request; overrides generation.max_tokens, and a mode's own value overrides it",
    )
    requests_per_user: int = Field(
        default=1, ge=1, description="Requests each user sends: total at a level = concurrent_users x this"
    )
    temperature: float = Field(default=0, ge=0, description="Overrides generation.temperature when set")
    timeout_seconds: float = Field(
        default=120, gt=0,
        description="HTTP timeout: longest wait to connect or for the next streamed bytes, not the total request time",
    )

    @model_validator(mode="after")
    def validate_modes(self) -> "LoadTestingConfig":
        if not self.modes:
            raise ValueError("load_testing requires at least one mode")
        names = [mode.name for mode in self.modes]
        if len(names) != len(set(names)):
            raise ValueError("load_testing mode names must be unique")
        return self


class LoadTestingModeConfig(BaseModel):
    """One prompt or multimodal payload in a load-test suite."""

    name: str = Field(
        ...,
        min_length=1,
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
        description="Stable lowercase name displayed with the result",
    )
    input: str = Field(..., min_length=1, description="Prompt text or file:// URI to a UTF-8 .txt/.md file")
    image: Optional[str] = Field(
        default=None,
        description="Optional file:// URI to a PNG, JPEG, WebP, or GIF image",
    )
    input_repetitions: int = Field(
        default=1,
        ge=1,
        description="Number of times to repeat the prompt before sending it",
    )
    max_output_tokens: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optional mode-specific output-token limit",
    )


class GenerationConfig(BaseModel):
    """Common generation parameters passed to providers when supported."""

    temperature: float | None = Field(default=None, ge=0)
    top_p: float | None = Field(default=None, gt=0, le=1)
    max_tokens: int | None = Field(default=None, ge=1)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    seed: int | None = None


# The lm_eval flags an experiment may set. Everything else is refused: `model`, `model_args` and
# `tasks` come from the provider and the benchmark list, `include_path` and `trust_remote_code`
# make lm_eval run code that is not ours, and `output_path`, `use_cache`, `wandb_args` or
# `hf_hub_log_args` write or send results somewhere else.
ALLOWED_HARNESS_ARGS = frozenset({
    "limit", "num_fewshot", "batch_size", "max_batch_size", "apply_chat_template",
    "fewshot_as_multiturn", "system_instruction", "seed", "gen_kw",
})
_SCALARS = (str, int, float, bool)
# lm_eval task and group names: letters, digits and `_ . : -`, never a path or a flag.
TASK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


def _check_harness_value(key: str, value: Any) -> None:
    if key == "gen_kw":
        if not isinstance(value, dict) or not all(
            isinstance(name, str) and isinstance(item, _SCALARS) for name, item in value.items()
        ):
            raise ValueError("extra_harness_args.gen_kw must be a mapping of plain values")
        return
    if not isinstance(value, _SCALARS):
        raise ValueError(f"extra_harness_args.{key} must be a plain value, not a list or mapping")
    if isinstance(value, str) and value.lstrip().startswith("-"):
        raise ValueError(f"extra_harness_args.{key} cannot start with '-' (it would be read as a flag)")


class ExperimentDefinition(BaseModel):
    """The declarative, user-authored description of an experiment (maps 1:1 to the YAML format)."""

    name: str
    description: Optional[str] = None
    providers: list[ProviderSpec] = Field(min_length=1)
    models: list[ModelSpec]
    benchmarks: list[str] = Field(default_factory=list)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    extra_harness_args: dict[str, Any] = Field(default_factory=dict)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    load_testing: Optional[LoadTestingConfig] = None

    @field_validator("benchmarks")
    @classmethod
    def benchmarks_are_task_names(cls, names: list[str]) -> list[str]:
        for name in names:
            if not TASK_NAME.fullmatch(name):
                raise ValueError(
                    f"The benchmark {name!r} is not a task name: use names such as gsm8k or mmlu "
                    "(lm_eval would read a path as a task file, and a file can run code)"
                )
        return names

    @field_validator("extra_harness_args")
    @classmethod
    def only_plain_harness_flags(cls, args: dict[str, Any]) -> dict[str, Any]:
        refused = sorted(set(args) - ALLOWED_HARNESS_ARGS)
        if refused:
            raise ValueError(
                f"extra_harness_args cannot set {', '.join(refused)}. "
                f"Allowed: {', '.join(sorted(ALLOWED_HARNESS_ARGS))}"
            )
        for key, value in args.items():
            _check_harness_value(key, value)
        return args

    @model_validator(mode="after")
    def check_unique_names(self) -> "ExperimentDefinition":
        names = [provider.instance_name for provider in self.providers]
        if len(names) != len(set(names)):
            raise ValueError("Provider names must be unique within an experiment")
        model_names = [model.name for model in self.models]
        if len(model_names) != len(set(model_names)):
            raise ValueError("Model names must be unique within an experiment")
        return self

    @model_validator(mode="after")
    def load_tested_servers_keep_the_measurement_honest(self) -> "ExperimentDefinition":
        """Flags that would re-enable a cache or change what is pinned cannot be passed to a load-tested server."""
        if self.load_testing is None:
            return self
        problems = []
        for spec in self.providers:
            for message in forbidden_load_test_flags(literal_extra_args(spec.options.get("extra_args"))):
                problems.append(f"Provider '{spec.instance_name}': extra_args {message}")
        if problems:
            raise ValueError(
                "extra_args cannot be used to change what a load test measures. " + "; ".join(problems)
            )
        return self

    def warnings(self) -> list[str]:
        """Everything this experiment will skip or ignore, as sentences: it still runs."""
        return [*self.catalogue_warnings(), *self.memory_limit_warnings()]

    def memory_limit_warnings(self) -> list[str]:
        """Providers that were asked for a memory cap (by option or ``MAX_MEMORY``) and cannot honour it."""
        try:
            from_env = memory_limit_from_env()
        except ValueError:
            from_env = None  # reported with its name when the experiment is created
        warnings = []
        for spec in self.providers:
            raw = spec.options.get("memory_limit")
            try:
                limit = from_env or (None if has_reference(raw) else parse_memory_limit(raw))
            except ValueError:
                continue
            if limit is None:
                continue
            mechanism, reason = memory_support(spec.resolve_template())
            if mechanism is None:
                warnings.append(
                    f"Provider '{spec.instance_name}': the memory limit {limit.text} is ignored: {reason}. "
                    "It will run without a cap, so its results are not comparable with capped providers."
                )
            elif mechanism == "vllm" and from_env and spec.options.get("gpu_memory_utilization") is not None:
                warnings.append(
                    f"Provider '{spec.instance_name}': MAX_MEMORY {limit.text} replaces its "
                    f"gpu_memory_utilization option ({spec.options['gpu_memory_utilization']}); "
                    "the limit is what is applied."
                )
        return warnings

    def catalogue_warnings(self) -> list[str]:
        """What a catalogue makes this experiment skip. A skipped model is not an error: the rest still runs."""
        provider_keys = sorted({provider.key for provider in self.providers})
        known = sorted(set(provider_keys) | set(available_template_names()))
        warnings: list[str] = []
        for model in self.models:
            if not model.serve:
                continue
            for name in sorted(set(model.serve) - set(known)):
                close = difflib.get_close_matches(name, known, n=1)
                suggestion = f" (did you mean '{close[0]}'?)" if close else ""
                warnings.append(
                    f"Model '{model.name}': '{name}' under serve is not a launcher template{suggestion}; "
                    f"that entry is ignored."
                )
            serving = [key for key in provider_keys if key in model.serve]
            missing = [key for key in provider_keys if key not in model.serve]
            if not serving:
                warnings.append(
                    f"Model '{model.name}' will not run: none of this experiment's providers "
                    f"({', '.join(provider_keys)}) has an entry for it under serve."
                )
            elif missing:
                warnings.append(
                    f"Model '{model.name}' is skipped by {', '.join(missing)} (no entry under serve); "
                    f"it runs on: {', '.join(serving)}."
                )
        return warnings


class JobRecord(BaseModel):
    """One (model, benchmark) unit of work within an experiment."""

    id: str = Field(default_factory=_new_id)
    experiment_id: str
    provider_name: str
    model: str
    benchmark: str
    kind: str = "benchmark"
    status: JobStatus = JobStatus.PENDING
    created_at: datetime = Field(default_factory=datetime.utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    error: Optional[str] = None
    result_path: Optional[str] = None
    log_path: Optional[str] = None
    progress: Optional[float] = Field(default=None, description="0-100 estimate if available")


class ExperimentRecord(BaseModel):
    """Persisted, runtime state of an experiment: definition + derived jobs + status."""

    id: str = Field(default_factory=_new_id)
    definition: ExperimentDefinition
    status: ExperimentStatus = ExperimentStatus.DRAFT
    jobs: list[JobRecord] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    started_at: Optional[datetime] = None

    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for job in self.jobs:
            counts[job.status.value] = counts.get(job.status.value, 0) + 1
        return {
            "id": self.id,
            "name": self.definition.name,
            "status": self.status.value,
            "total_jobs": len(self.jobs),
            "job_counts": counts,
        }


class ResultMetadata(BaseModel):
    model: str
    provider: str
    benchmark: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    duration_seconds: Optional[float] = None
    harness_version: Optional[str] = None
    git_commit: Optional[str] = None
    execution_config: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class BenchmarkResult(BaseModel):
    """One stored result: metadata + the raw metrics produced by lm-evaluation-harness."""

    metadata: ResultMetadata
    metrics: dict[str, Any] = Field(default_factory=dict)
    raw: Optional[dict[str, Any]] = Field(default=None, description="Full, untouched harness output")


class LoadTestingResult(BaseModel):
    """One load-test measurement for a model/provider/mode/concurrency level; memory metrics are in bytes."""

    model: str
    provider: str
    concurrent_users: int
    mode: str = "load"
    status: str = "Completed"
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    input: str
    prompt: str = ""
    input_filename: Optional[str] = None
    max_output_tokens: int
    requests_per_user: int
    provider_options: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
