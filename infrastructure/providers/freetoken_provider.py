"""FreeToken provider using a managed container, native process, or external server."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TextIO

import httpx

from infrastructure.providers.base import ModelInfo, Provider, ProviderError, ProviderStatus
from infrastructure.providers.docker_runtime import DockerContainerRuntime
from infrastructure.providers.model_cache import host_models_dir, huggingface_cache_dir
from infrastructure.serving import serving_flags

DEFAULT_PORT = 1919
DEFAULT_IMAGE = "benchlab-freetoken:0.2.3"
DOCKERFILE = Path(__file__).resolve().parents[1] / "docker" / "freetoken.Dockerfile"


class FreeTokenProvider(Provider):
    """Start a single-model FreeToken server or attach to one already running."""

    def __init__(self, config):
        super().__init__(config)
        options = config.options
        if "model" not in options:
            raise ProviderError("FreeToken provider requires 'model' in options")
        self._model = str(options["model"])
        self._manage = bool(options.get("manage", True))
        self._runtime_type = options.get("runtime", "docker")
        if self._runtime_type not in {"docker", "native"}:
            raise ProviderError("FreeToken runtime must be 'docker' or 'native'")
        self._docker = (
            DockerContainerRuntime() if self._manage and self._runtime_type == "docker" else None
        )
        self._container_name = f"benchlab-freetoken-{config.name}"
        self._image = options.get("image", DEFAULT_IMAGE)
        self._container_started = False
        self._host = str(options.get("host", "127.0.0.1"))
        self._port = int(options.get("port", DEFAULT_PORT))
        self._process: subprocess.Popen[str] | None = None
        self._log_file: TextIO | None = None
        self._log_path: Path | None = None

    def start(self) -> None:
        self.status = ProviderStatus.STARTING
        if not self._manage:
            return
        if self._docker:
            self._start_container()
            return
        if self._process and self._process.poll() is None:
            return
        options = self.config.options
        command = shlex.split(str(options.get("command", "ft")))
        command.extend([
            "serve", "--model", self._model, "--served-model-name", self._model,
            "--host", self._host, "--port", str(self._port),
        ])
        if options.get("api_key"):
            command.extend(["--api-key", str(options["api_key"])])
        command.extend(self._option_flags())
        command.extend(str(value) for value in options.get("extra_args", []))
        self._log_file = tempfile.NamedTemporaryFile(
            mode="w",
            prefix=f"benchlab-freetoken-{self.config.name}-",
            suffix=".log",
            delete=False,
            encoding="utf-8",
        )
        self._log_path = Path(self._log_file.name)
        try:
            cache = Path(options["host_models_dir"]) if options.get("host_models_dir") else huggingface_cache_dir()
            self._process = subprocess.Popen(
                command,
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
                text=True,
                env={**os.environ, "HF_HUB_CACHE": str(cache / "hub")},
            )
        except OSError as exc:
            self.status = ProviderStatus.ERROR
            self._log_file.close()
            raise ProviderError(f"Could not launch FreeToken with '{command[0]}': {exc}") from exc

    def _option_flags(self) -> list[str]:
        """Flags for the declared options plus concurrency and prefix-cache settings."""
        options = self.config.options
        users, prefix_cache, context = self._serving_settings(
            "freetoken", options.get("max_running_requests"), options.get("max_seq_len_override"))
        values = {
            "--gpu": options.get("gpu"),
            "--max-running-requests": users,
            "--max-output-tokens": options.get("max_output_tokens"),
            "--max-seq-len-override": context,
        }
        flags = [part for flag, value in values.items() if value is not None for part in (flag, str(value))]
        return flags + serving_flags("freetoken", users, prefix_cache)

    def _start_container(self) -> None:
        options = self.config.options
        model_path = self._model
        host_root = host_models_dir()
        default_cache = str(host_root / "huggingface") if host_root else "benchlab-freetoken-hf-cache"
        volumes = {
            str(options.get("host_models_dir") or default_cache): {
                "bind": "/root/.cache/huggingface",
                "mode": "rw",
            }
        }
        if model_path.startswith("/"):
            model = Path(model_path)
            if not model.name:
                raise ProviderError("FreeToken model path must name a file or directory")
            parent = str(model.parent)
            if parent in volumes:
                model_path = f"{volumes[parent]['bind']}/{model.name}"
            else:
                volumes[parent] = {"bind": "/models", "mode": "ro"}
                model_path = f"/models/{model.name}"
        command = [
            "serve", "--model", model_path, "--served-model-name", self._model,
            "--host", "0.0.0.0", "--port", str(DEFAULT_PORT),
        ]
        command.extend(self._option_flags())
        command.extend(str(value) for value in options.get("extra_args", []))
        environment = {}
        if self.api_key():
            environment["FREETOKEN_API_KEY"] = self.api_key()
        if options.get("hf_token"):
            environment["HF_TOKEN"] = options["hf_token"]
        try:
            if self._image == DEFAULT_IMAGE:
                self._docker.ensure_image_built(self._image, DOCKERFILE)
            self._docker.run(
                name=self._container_name,
                image=self._image,
                command=command,
                environment=environment,
                ports={f"{DEFAULT_PORT}/tcp": self._port},
                volumes=volumes,
                gpus=True,
                shm_size=options.get("shm_size", "1g"),
            )
            self._container_started = True
        except Exception as exc:  # noqa: BLE001 - report Docker and image build errors as provider failures
            self.status = ProviderStatus.ERROR
            self._last_error = str(exc)
            raise ProviderError(f"Failed to start FreeToken container: {exc}") from exc

    def stop(self) -> None:
        self.status = ProviderStatus.STOPPING
        if self._docker and self._container_started:
            self._docker.stop(self._container_name)
            self._container_started = False
        if self._process and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        if self._log_file:
            self._log_file.close()
        self.status = ProviderStatus.STOPPED

    def _health_check(self) -> bool:
        if self._process and self._process.poll() is not None:
            self._last_error = f"FreeToken exited with code {self._process.returncode}"
            return False
        try:
            response = httpx.get(f"{self._server_base()}/health", timeout=5.0)
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    def wait_until_ready(self, timeout: float = 1800.0, poll_interval: float = 2.0) -> None:
        timeout = float(self.config.options.get("ready_timeout_seconds", timeout))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._docker and self._container_started and not self._docker.is_running(self._container_name):
                self.status = ProviderStatus.ERROR
                details = self.logs(tail=50)
                self._last_error = f"FreeToken container exited before becoming ready.\n{details}"
                raise ProviderError(self._last_error)
            if self._process and self._process.poll() is not None:
                self.status = ProviderStatus.ERROR
                self._last_error = (
                    f"FreeToken exited with code {self._process.returncode}.\n{self.logs(tail=50)}"
                )
                raise ProviderError(self._last_error)
            if self._health_check():
                self.status = ProviderStatus.READY
                return
            time.sleep(poll_interval)
        self.status = ProviderStatus.ERROR
        self._last_error = f"Provider '{self.config.name}' did not become ready within {timeout}s"
        if self._docker or self._process:
            self._last_error += f"\n{self.logs(tail=50)}"
        raise ProviderError(self._last_error)

    def list_models(self) -> list[ModelInfo]:
        headers = {"Authorization": f"Bearer {self.api_key()}"} if self.api_key() else {}
        try:
            response = httpx.get(f"{self.endpoint()}/models", headers=headers, timeout=10.0)
            response.raise_for_status()
            data = response.json().get("data", [])
            return [ModelInfo(id=item["id"], name=item["id"]) for item in data]
        except httpx.HTTPError:
            return [ModelInfo(id=self._model, name=self._model)]

    def endpoint(self) -> str:
        return f"{self._server_base()}/v1"

    def logs(self, tail: int = 200) -> str:
        if self._docker:
            return self._docker.logs(self._container_name, tail=tail)
        if not self._log_path or not self._log_path.exists():
            return ""
        return "\n".join(self._log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-tail:])

    def _server_base(self) -> str:
        if self._docker:
            return f"http://{self._container_name}:{DEFAULT_PORT}"
        host = "127.0.0.1" if self._host in {"0.0.0.0", "::"} else self._host
        return f"http://{host}:{self._port}"
