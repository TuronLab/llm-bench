"""FreeToken provider backed by its native ``ft serve`` command."""

from __future__ import annotations

import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import TextIO

import httpx

from infrastructure.providers.base import ModelInfo, Provider, ProviderError, ProviderStatus

DEFAULT_PORT = 1919


class FreeTokenProvider(Provider):
    """Start a single-model FreeToken server or attach to one already running.

    ``ft serve`` uses the OpenAI-compatible API expected by the rest of the
    framework. The executable and CUDA runtime are intentionally supplied by
    the host environment instead of becoming dependencies of this project.
    """

    def __init__(self, config):
        super().__init__(config)
        options = config.options
        if "model" not in options:
            raise ProviderError("FreeToken provider requires 'model' in options")
        self._model = str(options["model"])
        self._manage = bool(options.get("manage", True))
        self._host = str(options.get("host", "127.0.0.1"))
        self._port = int(options.get("port", DEFAULT_PORT))
        self._process: subprocess.Popen[str] | None = None
        self._log_file: TextIO | None = None
        self._log_path: Path | None = None

    def start(self) -> None:
        self.status = ProviderStatus.STARTING
        if not self._manage:
            return
        if self._process and self._process.poll() is None:
            return
        options = self.config.options
        command = shlex.split(str(options.get("command", "ft")))
        command.extend(["serve", "--model", self._model, "--host", self._host, "--port", str(self._port)])
        if options.get("api_key"):
            command.extend(["--api-key", str(options["api_key"])])
        for option, flag in {
            "gpu": "--gpu",
            "max_running_requests": "--max-running-requests",
            "max_output_tokens": "--max-output-tokens",
            "max_seq_len_override": "--max-seq-len-override",
        }.items():
            if options.get(option) is not None:
                command.extend([flag, str(options[option])])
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
            self._process = subprocess.Popen(
                command,
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except OSError as exc:
            self.status = ProviderStatus.ERROR
            self._log_file.close()
            raise ProviderError(f"Could not launch FreeToken with '{command[0]}': {exc}") from exc

    def stop(self) -> None:
        self.status = ProviderStatus.STOPPING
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
        if not self._log_path or not self._log_path.exists():
            return ""
        return "\n".join(self._log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-tail:])

    def _server_base(self) -> str:
        host = "127.0.0.1" if self._host in {"0.0.0.0", "::"} else self._host
        return f"http://{host}:{self._port}"
