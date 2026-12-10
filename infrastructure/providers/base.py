"""
Provider abstraction layer.

Every inference provider implements the `Provider` interface defined here. The
benchmark engine and the scheduler only ever talk to this interface, never to a
concrete implementation, which keeps the framework provider-agnostic.

Servers that this framework starts (vLLM, llama.cpp, Ollama, oMLX, Magnitude,
...) all share one implementation, `LauncherProvider`, configured by a launcher
template; adding one means adding a YAML file to `infrastructure/launchers/`,
not code. Other kinds of provider subclass `Provider` and register in
`infrastructure/providers/registry.py`.
"""

from __future__ import annotations

import abc
import dataclasses
import enum
import time
from typing import Any, NamedTuple, Optional

from infrastructure.memory_limit import MemoryLimit, memory_limit_from_env, parse_memory_limit
from infrastructure.providers.launcher_templates import LauncherTemplate
from infrastructure.serving import (
    max_concurrent_users_from_env,
    max_context_length_from_env,
    prefix_cache_from_env,
    serving_metadata,
)


def join_model_args(args: dict[str, Any]) -> str:
    """lm_eval's ``--model_args`` string. A comma inside a value would start another ``key=value``
    (``model: m,trust_remote_code=True``), so it is refused."""
    for key, value in args.items():
        if "," in str(value):
            raise ProviderError(f"The {key} '{value}' contains a comma, which cannot be passed to lm_eval")
    return ",".join(f"{key}={value}" for key, value in args.items())


class ProviderStatus(str, enum.Enum):
    """Lifecycle state of a provider instance."""

    STOPPED = "stopped"
    STARTING = "starting"
    READY = "ready"
    ERROR = "error"
    STOPPING = "stopping"


class ProviderError(RuntimeError):
    """Raised when a provider fails to start, stop, or respond."""


class ServingSettings(NamedTuple):
    """Effective concurrency, prefix-cache and per-user context settings."""

    users: Optional[int]
    prefix_cache: bool
    context_length: Optional[int]
    memory: Optional[MemoryLimit] = None


@dataclasses.dataclass
class ModelInfo:
    """Minimal, provider-agnostic description of a model."""

    id: str
    name: str
    size_bytes: Optional[int] = None
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class ProviderConfig:
    """
    Generic configuration bag for a provider instance.

    Concrete providers read whichever keys they need out of `options`. For
    launchers the available options and their defaults are the `options` of
    the template in `infrastructure/launchers/<name>.yaml`.
    """

    name: str
    # The launcher template name (or the name of a custom command): the value
    # stored in the results' provider column.
    type: str
    options: dict[str, Any] = dataclasses.field(default_factory=dict)
    # The resolved launcher template. When omitted, the built-in template
    # called `type` is used.
    template: Optional[LauncherTemplate] = None
    # Whether this provider instance can safely serve more than one
    # concurrent benchmark job. Most local single-GPU deployments cannot.
    supports_concurrency: bool = False
    # The options as the experiment wrote them, with ``${VAR}`` references still
    # unresolved: this is what results record. ``options`` holds the resolved values.
    recorded_options: Optional[dict[str, Any]] = None
    # Text read from the environment: never logged or stored.
    secret_values: tuple[str, ...] = ()

    @property
    def recorded(self) -> dict[str, Any]:
        """The options to write into a result, free of anything read from the environment."""
        return self.options if self.recorded_options is None else self.recorded_options


class Provider(abc.ABC):
    """
    Common interface every inference provider must implement.

    Lifecycle contract:
        start()              -> begin launching the provider server (may be async under the hood)
        wait_until_ready()   -> block (with timeout) until the endpoint accepts requests
        endpoint()           -> return the OpenAI-compatible base URL to hit
        list_models()        -> enumerate models currently servable
        stop()                -> tear down the provider server and release resources
    """

    def __init__(self, config: ProviderConfig):
        self.config = config
        self.status: ProviderStatus = ProviderStatus.STOPPED
        self._last_error: Optional[str] = None
        # Effective concurrency / prefix-cache settings, recorded with results.
        self.serving_info: Optional[dict[str, Any]] = None

    def _serving_settings(self, runtime: str, option_users: Optional[int] = None,
                          option_context: Optional[int] = None,
                          option_memory: Optional[str] = None, record: bool = True) -> ServingSettings:
        """Resolve the serving environment variables for ``runtime``.

        ``MAX_CONCURRENT_USERS``, ``ENABLE_PREFIX_CACHE``, ``MAX_CONTEXT_LENGTH``
        and ``MAX_MEMORY`` win when set; ``option_users``, ``option_context`` and
        ``option_memory`` are the provider's own options, used only when the
        matching variable is unset. The result is also stored in
        ``serving_info`` for the results table, unless ``record`` is false (a caller that only
        needs the values must not overwrite what the launch already recorded).
        """
        try:
            env_users = max_concurrent_users_from_env()
            env_context = max_context_length_from_env()
            env_memory = memory_limit_from_env()
            prefix_cache = prefix_cache_from_env()
            memory = env_memory or parse_memory_limit(option_memory)
        except ValueError as exc:
            self.status = ProviderStatus.ERROR
            self._last_error = str(exc)
            raise ProviderError(str(exc)) from exc
        users = env_users if env_users is not None else option_users
        context = env_context if env_context is not None else option_context
        if record:
            self.serving_info = serving_metadata(runtime, users, prefix_cache, context)
        return ServingSettings(users, prefix_cache, context, memory)

    # -- lifecycle -----------------------------------------------------

    @abc.abstractmethod
    def start(self) -> None:
        """Launch the provider (container, subprocess, or no-op for remote APIs)."""
        raise NotImplementedError

    @abc.abstractmethod
    def stop(self) -> None:
        """Tear down the provider and release any resources it holds."""
        raise NotImplementedError

    def wait_until_ready(self, timeout: float = 300.0, poll_interval: float = 2.0) -> None:
        """
        Poll the provider until it reports readiness or `timeout` seconds elapse.

        Default implementation repeatedly calls `_health_check`; providers may
        override this entirely if a different readiness strategy is needed.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._health_check():
                self.status = ProviderStatus.READY
                return
            time.sleep(poll_interval)
        self.status = ProviderStatus.ERROR
        raise ProviderError(f"Provider '{self.config.name}' did not become ready within {timeout}s")

    @abc.abstractmethod
    def _health_check(self) -> bool:
        """Return True if the provider's endpoint is currently reachable and healthy."""
        raise NotImplementedError

    # -- introspection ---------------------------------------------------

    @abc.abstractmethod
    def list_models(self) -> list[ModelInfo]:
        """Return the models currently available through this provider."""
        raise NotImplementedError

    @abc.abstractmethod
    def endpoint(self) -> str:
        """Return the base URL lm-evaluation-harness should target."""
        raise NotImplementedError

    def api_key(self) -> Optional[str]:
        """Return the API key to use, if any. Defaults to none (local providers)."""
        return self.config.options.get("api_key")

    def memory_sample(self) -> dict | None:
        """Memory attributed to the server this provider started, when available.

        Providers that do not start a process (remote APIs, in-process
        evaluation) have nothing to attribute and return ``None``.
        """
        return None

    # -- hooks the experiment service calls on every provider ------------------
    # Providers that start a server override these; the defaults suit providers
    # that serve exactly the model identifier they are given.

    def use_prepared(self, prepared: Any) -> None:
        """Receive the result of the download done before the server starts."""

    def ensure_model(self, identifier: str) -> None:
        """Make ``identifier`` available on the running server (download it, if needed)."""

    def served_model_name(self, identifier: str) -> str:
        """The model name to send in requests for the model ``identifier`` names."""
        return identifier

    def warmup_model(self, model: str) -> None:
        """Load ``model`` so that loading is never part of a measurement."""

    def vision_compatibility(self, model: str) -> tuple[bool, str]:
        """Discover whether ``model`` accepts OpenAI-style image content.

        A negative result intentionally means that no image request should be
        attempted. Providers may override this when they expose a richer
        model-inspection API than ``/v1/models``.
        """
        configured = self._configured_vision_compatibility(model)
        if configured is not None:
            return configured
        endpoint = self.endpoint().rstrip("/")
        if not endpoint:
            return False, "provider does not expose an OpenAI-compatible endpoint"
        try:
            import httpx

            headers = {"Authorization": f"Bearer {self.api_key()}"} if self.api_key() else {}
            response = httpx.get(f"{endpoint}/models", headers=headers, timeout=10.0)
            response.raise_for_status()
            candidates = response.json().get("data", [])
        except Exception as exc:  # noqa: BLE001 - capability discovery must not send an image on failure
            return False, f"could not inspect model capabilities ({exc})"
        model_info = next((item for item in candidates if item.get("id") == model), None)
        if model_info and _advertises_image_input(model_info):
            return True, "model advertises image input through /models"
        return False, "model does not advertise image input support through /models"

    def _configured_vision_compatibility(self, model: str) -> tuple[bool, str] | None:
        """Return an explicit user declaration, if the provider has one."""
        if isinstance(self.config.options.get("vision_capable"), bool):
            return self.config.options["vision_capable"], "vision_capable provider option"
        vision_models = self.config.options.get("vision_models", [])
        if isinstance(vision_models, str):
            vision_models = [vision_models]
        if isinstance(vision_models, list) and ("*" in vision_models or model in vision_models):
            return True, "model is listed in the vision_models provider option"
        return None

    def harness_model_type(self) -> str:
        """
        Return the lm-evaluation-harness `--model` value appropriate for this
        provider. Nearly all providers here expose an OpenAI-compatible
        chat/completions API, so `local-completions` / `local-chat-completions`
        (the harness's generic OpenAI-API model type) is the sane default.
        """
        return self.config.options.get("harness_model_type", "local-chat-completions")

    def harness_model_args(self, model: str) -> str:
        """
        Build the comma-separated `--model_args` string lm-evaluation-harness
        expects for OpenAI-compatible backends. Providers may override this
        for backends with different requirements.
        """
        base = self.endpoint().rstrip("/")
        args = {
            "model": model,
            "base_url": f"{base}/chat/completions",
            "num_concurrent": 1
            if not self.config.supports_concurrency
            else self.config.options.get("num_concurrent", 4),
            "max_retries": 3,
            "tokenized_requests": False,
        }
        # The key is deliberately not here: lm_eval takes it from OPENAI_API_KEY (the runner
        # sets it), while anything in --model_args is copied into the result and the log.
        return join_model_args(args)

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    def __repr__(self) -> str:  # pragma: no cover - convenience only
        return f"<{self.__class__.__name__} name={self.config.name!r} status={self.status.value}>"


def _advertises_image_input(model_info: dict[str, Any]) -> bool:
    """Recognize common OpenAI-compatible capability fields without guessing."""
    modality_keys = {
        "capabilities",
        "features",
        "input_modalities",
        "input_types",
        "modalities",
        "supported_input_types",
        "supported_modalities",
    }
    for key, value in model_info.items():
        normalized_key = str(key).lower()
        if normalized_key in {"vision", "supports_vision", "image_input", "supports_images"}:
            if value is True:
                return True
        if normalized_key in modality_keys and _contains_image_modality(value):
            return True
        if isinstance(value, dict) and _advertises_image_input(value):
            return True
    return False


def _contains_image_modality(value: Any) -> bool:
    if isinstance(value, str):
        return value.lower() in {"image", "vision", "image_url"}
    if isinstance(value, list):
        return any(_contains_image_modality(item) for item in value)
    if isinstance(value, dict):
        return any(
            (str(key).lower() in {"vision", "image", "image_input", "supports_vision"} and item is True)
            or _contains_image_modality(item)
            for key, item in value.items()
        )
    return False
