"""The one provider behind every server this framework starts.

A ``LauncherProvider`` runs the command of a launcher template as a local
process (a ``docker run`` command is just such a command), waits until the
OpenAI-compatible endpoint answers, and later measures and stops everything
that process started. What differs between vLLM, llama.cpp, Ollama, oMLX,
Magnitude and the rest lives in the template, not here.
"""

from __future__ import annotations

import importlib.metadata
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path
from typing import Mapping, Optional, Sequence

import httpx

from infrastructure.providers import docker_cli
from infrastructure.providers.base import ModelInfo, Provider, ProviderConfig, ProviderError, ProviderStatus
from infrastructure.providers.launcher_render import (
    LOCAL_HOST,
    LaunchRenderError,
    build_values,
    plan_launch,
    render_command,
)
from infrastructure.providers.launcher_templates import LauncherTemplate, builtin_templates, memory_support
from infrastructure.providers.model_downloads import (
    ModelDownloadError,
    PreparedModel,
    local_models_dir,
    prepare_model,
    pull_ollama_model,
    run_download_command,
)
from infrastructure.memory_limit import MemoryLimit, MemoryPlan, device_memory_bytes, plan_memory_limit
from infrastructure.providers.gpu_utilization import gpu_serves_process, gpu_utilization
from infrastructure.providers.native_memory import process_tree_memory
from infrastructure.providers.option_env import mask_secrets
from infrastructure.providers.process_runtime import ManagedProcess

logger = logging.getLogger("benchlab.providers.launcher")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOCKER_STOP_TIMEOUT_SECONDS = 15
PROCESS_STOP_TIMEOUT_SECONDS = 10
DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 7200
VERSION_TIMEOUT_SECONDS = 5
LOG_TAIL_ON_FAILURE = 50


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOCAL_HOST, 0))
        return sock.getsockname()[1]


def _port_in_use(port: int) -> bool:
    try:
        with socket.create_connection((LOCAL_HOST, port), timeout=0.5):
            return True
    except OSError:
        return False


def _as_path(value: str) -> str:
    """``hf:owner/repo/QUANT/file.gguf`` and ``owner/repo:QUANT`` as one lowercase path."""
    return value.lower().removeprefix("hf:").replace(":", "/")


def _listed_under(identifier: str, served_ids: Sequence[str]) -> list[str]:
    """Ids listed inside the Hugging Face repository or quantization ``identifier`` names.

    Magnitude lists a GGUF in pieces as ``hf:<owner>/<repo>/<quant>/<file>.gguf``
    and one in a single file as ``hf:<owner>/<repo>/<file>.gguf``, with the
    quantization only in the file name. ``owner/repo:QUANT`` names the files
    under the first path or the ones of that repository whose name carries
    exactly that quantization (``Q4_K`` is not ``Q4_K_M``). Several matches
    (a repository with no quantization given) are returned as they are, for the
    caller to refuse: guessing would benchmark the wrong file.
    """
    if "/" not in identifier:
        return []
    prefix = _as_path(identifier)
    listed = [served for served in served_ids
              if _as_path(served) == prefix or _as_path(served).startswith(f"{prefix}/")]
    repository, _, quantization = identifier.lower().removeprefix("hf:").partition(":")
    if listed or not quantization:
        return listed
    in_name = re.compile(rf"(?<![a-z0-9_]){re.escape(quantization)}(?![a-z0-9_])")
    return [served for served in served_ids
            if _as_path(served).startswith(f"{repository}/") and in_name.search(_as_path(served).rsplit("/", 1)[-1])]


def match_served_id(identifier: str, served_ids: Sequence[str], allow_single: bool) -> Optional[str]:
    """The id a server lists for the model ``identifier`` names, if any.

    Servers rename models: oMLX lists a directory name, Ollama adds ``:latest``,
    and a Hugging Face id carries an organisation or a quantization suffix. A
    server that holds a single model serves it whatever it calls it
    (``allow_single``); a shared server that lists some other model must not be
    mistaken for the requested one.
    """
    if identifier in served_ids:
        return identifier
    lowered = {served.lower(): served for served in served_ids}
    leaf = identifier.split("/")[-1]
    candidates = [identifier, identifier.replace("/", "--"), leaf, leaf.split(":")[0]]
    if ":" not in identifier:
        candidates.append(f"{identifier}:latest")
    for candidate in candidates:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    under = _listed_under(identifier, served_ids)
    if len(under) == 1:
        return under[0]
    if allow_single and len(served_ids) == 1:
        return served_ids[0]
    return None


class LauncherProvider(Provider):
    """Starts a server from its launcher template and exposes its OpenAI-compatible API.

    ``config.options["model"]`` is the identifier of the model a single-model
    server serves. A shared server (``multi_model``) is started once and given
    models afterwards with ``ensure_model``.
    """

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        template = config.template or builtin_templates().get(config.type)
        if template is None or template.kind != "server":
            raise ProviderError(f"'{config.type}' is not a launchable server template")
        self.template: LauncherTemplate = template
        self._options = dict(config.options)
        self._process: Optional[ManagedProcess] = None
        self._port: Optional[int] = None
        self._container_name: Optional[str] = None
        self._prepared: Optional[PreparedModel] = None
        self._env: dict[str, str] = {}
        self._served: dict[str, str] = {}
        self._warmed: set[str] = set()
        self.resource_info = None
        self.runtime_version: Optional[str] = None

    # -- downloads ------------------------------------------------------

    @property
    def model(self) -> Optional[str]:
        return self._options.get("model")

    def prepare(self, model: Optional[str] = None) -> PreparedModel:
        """Download what the server needs before it starts. Safe to call repeatedly."""
        identifier = model or self.model
        if not identifier:
            return PreparedModel()
        try:
            prepared = prepare_model(self.template, identifier, self._options)
        except ModelDownloadError as exc:
            raise ProviderError(str(exc)) from exc
        if identifier == self.model:
            self._prepared = prepared
        return prepared

    def use_prepared(self, prepared: PreparedModel) -> None:
        self._prepared = prepared

    def ensure_model(self, identifier: str) -> None:
        """Download ``identifier`` through the running server, for strategies that need it up."""
        if self._options.get("prepare_model") is False:
            return
        strategy = self.template.download
        timeout = float(self._options.get("download_timeout_seconds", DEFAULT_DOWNLOAD_TIMEOUT_SECONDS))
        try:
            if strategy == "ollama":
                pull_ollama_model(self._server_root(), identifier, idle_timeout=timeout)
            elif strategy == "command":
                values = self._values(identifier, self._prepared or PreparedModel())
                argv = render_command(self.template.download_command or "", values)
                run_download_command(argv, self._env or dict(os.environ), timeout=timeout)
        except (ModelDownloadError, LaunchRenderError, httpx.HTTPError) as exc:
            raise ProviderError(str(exc)) from exc

    # -- lifecycle ------------------------------------------------------

    def start(self) -> None:
        self.status = ProviderStatus.STARTING
        try:
            self._launch()
        except ProviderError as exc:
            self.status = ProviderStatus.ERROR
            self._last_error = str(exc)
            raise

    def _launch(self) -> None:
        template, options = self.template, self._options
        settings = self._serving_settings(
            template.serving,
            option_users=options.get("max_concurrent_users"),
            option_context=options.get("context_length", template.options.get("context_length")),
            option_memory=options.get("memory_limit"),
        )
        users, prefix_cache, context = settings.users, settings.prefix_cache, settings.context_length
        self._preflight()
        memory = self._memory_plan(settings.memory)
        prepared = self._prepared if self._prepared is not None else self.prepare()
        port = template.port or _free_port()
        container = (f"benchlab-{re.sub(r'[^A-Za-z0-9_.-]+', '-', self.config.name)}-{uuid.uuid4().hex[:8]}"
                     if template.is_docker else None)
        try:
            plan = plan_launch(
                template, options, model=self.model, port=port, container_name=container,
                models_dir=str(local_models_dir()), users=users, prefix_cache=prefix_cache,
                context_length=context, model_path=prepared.model_path or self.model,
                snapshot_dir=prepared.snapshot_dir, memory=memory,
            )
        except (ValueError, TypeError) as exc:  # LaunchRenderError is a ValueError
            raise ProviderError(f"Cannot build the {template.name} command: {exc}") from exc
        env = os.environ.copy()
        env.update(plan.env.set)
        for name in plan.env.unset:
            env.pop(name, None)
        self._env = env
        if container:
            docker_cli.remove_container(container)  # a stale container of the same name
        self._process = ManagedProcess(
            plan.argv, env, name=self.config.name,
            on_stop=(lambda: docker_cli.remove_container(container)) if container else None,
        )
        try:
            self._process.start()
        except OSError as exc:
            raise ProviderError(str(exc)) from exc
        self._port, self._container_name = port, container
        logger.info("Started %s on port %s: %s", template.name, port,
                    mask_secrets(shlex.join(plan.argv), self._options, self.config.secret_values))

    def _memory_plan(self, limit: Optional[MemoryLimit]) -> Optional[MemoryPlan]:
        """How the memory limit reaches this server, and a note of it for the results.

        ``None`` when there is no limit, or when this launcher cannot honour one: that is ignored
        with a warning saying why, and the result records it. A limit the launcher could honour
        but that cannot be applied here (a size that needs the GPU's memory, on a machine that
        has none) fails the provider: running it uncapped would make the comparison untrue.
        """
        mechanism, reason = memory_support(self.template)
        if limit is None:
            if self.serving_info is not None:
                self._note_memory("none")
            return None
        if mechanism is None:
            logger.warning("%s: the memory limit %s is ignored: %s", self.config.name, limit.text, reason)
            self._note_memory(f"not configurable: {reason} (ignored)")
            return None
        try:
            plan = plan_memory_limit(mechanism, limit, device_memory_bytes(mechanism))
        except ValueError as exc:
            raise ProviderError(f"Cannot apply the memory limit {limit.text} to {self.template.name}: {exc}") from exc
        self._note_memory(plan.description)
        return plan

    def _note_memory(self, text: str) -> None:
        self.serving_info = {**(self.serving_info or {}), "memory_limit": text}

    def _preflight(self) -> None:
        template = self.template
        for executable in template.requires:
            if shutil.which(executable) is None:
                hint = f" {template.install_hint}." if template.install_hint else ""
                raise ProviderError(f"'{executable}' was not found in PATH.{hint}")
        if template.is_docker:
            if not docker_cli.docker_available():
                raise ProviderError("Docker is not running: start Docker and try again")
            self._build_bundled_image()
        if template.port and _port_in_use(template.port):
            raise ProviderError(
                f"Port {template.port} is already in use, and {template.name} cannot listen on another "
                f"one. Stop whatever is using it (for example the {template.name} app) and try again."
            )

    def _build_bundled_image(self) -> None:
        build = self.template.docker_build
        if build is None:
            return
        image = self._options.get("image", self.template.options.get("image"))
        if image != build.image:
            return  # a custom image is the user's to provide
        try:
            docker_cli.ensure_image_built(image, PROJECT_ROOT / build.dockerfile)
        except docker_cli.DockerError as exc:
            raise ProviderError(str(exc)) from exc

    def stop(self) -> None:
        self.status = ProviderStatus.STOPPING
        try:
            if self._process is not None:
                timeout = DOCKER_STOP_TIMEOUT_SECONDS if self._container_name else PROCESS_STOP_TIMEOUT_SECONDS
                self._process.stop(timeout=timeout)  # also removes the container, see _launch
        finally:
            self.status = ProviderStatus.STOPPED

    def wait_until_ready(self, timeout: Optional[float] = None, poll_interval: float = 1.0) -> None:
        limit = float(timeout if timeout is not None else
                      self._options.get("ready_timeout_seconds", self.template.ready_timeout_seconds))
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if self._process is None or not self._process.running:
                self.status = ProviderStatus.ERROR
                code = self._process.returncode if self._process else None
                self._last_error = f"{self.template.name} exited ({code}) before it was ready.\n{self.logs()}"
                raise ProviderError(self._last_error)
            if self._health_check():
                self.status = ProviderStatus.READY
                self.runtime_version = self._detect_version()
                return
            time.sleep(poll_interval)
        self.status = ProviderStatus.ERROR
        self._last_error = (f"{self.template.name} did not become ready within {limit:g}s.\n"
                            f"{self.logs(tail=LOG_TAIL_ON_FAILURE)}")
        raise ProviderError(self._last_error)

    def _health_check(self) -> bool:
        try:
            return httpx.get(f"{self._server_root()}{self.template.health}",
                             headers=self._auth_headers(), timeout=5.0).status_code == 200
        except httpx.HTTPError:
            return False

    def _detect_version(self) -> Optional[str]:
        """Best-effort version of the server software, recorded with the results."""
        template = self.template
        try:
            if template.version_package:
                return importlib.metadata.version(template.version_package)
            if template.version_command and not template.is_docker:
                result = subprocess.run(shlex.split(template.version_command), capture_output=True,
                                        text=True, timeout=VERSION_TIMEOUT_SECONDS, env=self._env or None)
                lines = [line.strip() for line in (result.stdout or result.stderr).splitlines()
                         if line.strip() and not line.lower().startswith("warning")]
                return lines[0] if lines else None
        except (importlib.metadata.PackageNotFoundError, OSError, subprocess.SubprocessError):
            logger.debug("Could not read the %s version", template.name, exc_info=True)
        return None

    # -- endpoint -------------------------------------------------------

    def _server_root(self) -> str:
        if self._port is None:
            raise ProviderError(f"{self.template.name} has not been started")
        return f"http://{LOCAL_HOST}:{self._port}"

    def endpoint(self) -> str:
        return "" if self._port is None else f"{self._server_root()}{self.template.base_path.rstrip('/')}"

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key()}"} if self.api_key() else {}

    def list_models(self) -> list[ModelInfo]:
        try:
            response = httpx.get(f"{self.endpoint()}/models", headers=self._auth_headers(), timeout=10.0)
            response.raise_for_status()
            return [ModelInfo(id=item["id"], name=item["id"]) for item in response.json().get("data", [])]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise ProviderError(f"Could not list {self.template.name} models: {exc}") from exc

    def served_model_name(self, identifier: str) -> str:
        """The id to send in requests for the model ``identifier`` names."""
        if identifier in self._served:
            return self._served[identifier]
        try:
            served_ids = [model.id for model in self.list_models()]
        except ProviderError:
            return identifier  # cannot be checked; the server will say if it is wrong
        if not served_ids:
            return identifier
        match = match_served_id(identifier, served_ids, allow_single=not self.template.multi_model)
        if match is None:
            raise ProviderError(
                f"{self.template.name} does not list '{identifier}'. It serves: {', '.join(served_ids)}"
            )
        self._served[identifier] = match
        return match

    def warmup_model(self, model: str) -> None:
        """Load ``model`` with one tiny request so loading is never part of a measurement."""
        if model in self._warmed:
            return
        timeout = float(self._options.get("ready_timeout_seconds", self.template.ready_timeout_seconds))
        try:
            response = httpx.post(
                f"{self.endpoint()}/chat/completions", headers=self._auth_headers(), timeout=timeout,
                json={"model": model, "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 1},
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            detail = exc.response.text if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            raise ProviderError(
                f"{self.template.name} model {model} failed to load: {detail}\n{self.logs(tail=LOG_TAIL_ON_FAILURE)}"
            ) from exc
        self._warmed.add(model)

    def vision_compatibility(self, model: str) -> tuple[bool, str]:
        configured = self._configured_vision_compatibility(model)
        if configured is not None:
            return configured
        if self.template.vision_probe == "ollama":
            try:
                response = httpx.post(f"{self._server_root()}/api/show", json={"model": model}, timeout=10.0)
                response.raise_for_status()
                if "vision" in response.json().get("capabilities", []):
                    return True, "model advertises vision through Ollama /api/show"
                return False, "model does not advertise vision through Ollama /api/show"
            except (httpx.HTTPError, ValueError) as exc:
                return False, f"could not inspect Ollama model capabilities ({exc})"
        return super().vision_compatibility(model)

    # -- measurement ----------------------------------------------------

    def memory_sample(self) -> Optional[dict]:
        """What everything the launched command started consumes, never host totals.

        Memory and CPU time come from its own processes; the GPU load is the
        device's, and is only included when the server can be what loads it.
        """
        if self._process is None or not self._process.running:
            return None
        in_container = bool(self._container_name)
        if in_container:
            sample = docker_cli.container_memory(self._container_name)
        else:
            sample = process_tree_memory(self._process.pid)
        if not sample:
            return sample
        memory_type = str(self._options.get("memory_type", "")).lower()
        if memory_type in {"unified", "separate"}:
            sample = {**sample, "type": memory_type.title()}
        if gpu_serves_process(sample, in_container):
            sample = {**sample, **(gpu_utilization() or {})}
        return sample

    def logs(self, tail: int = 200) -> str:
        return self._process.logs(tail=tail) if self._process else ""

    def _values(self, model: str, prepared: PreparedModel) -> Mapping[str, object]:
        settings = self._serving_settings(
            self.template.serving,
            option_users=self._options.get("max_concurrent_users"),
            option_context=self._options.get("context_length", self.template.options.get("context_length")),
            option_memory=self._options.get("memory_limit"),
            record=False,  # the launch recorded them, with the note about the memory limit
        )
        return build_values(
            self.template, self._options, model=model, port=self._port or 0,
            container_name=self._container_name, models_dir=str(local_models_dir()), users=settings.users,
            prefix_cache=settings.prefix_cache, context_length=settings.context_length,
            model_path=prepared.model_path or model, snapshot_dir=prepared.snapshot_dir,
        )
