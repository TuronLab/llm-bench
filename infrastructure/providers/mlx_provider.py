"""Managed native model servers controlled through the macOS host agent."""

from __future__ import annotations

import os
import time
from pathlib import Path

import httpx

from infrastructure.providers.base import ModelInfo, Provider, ProviderError, ProviderStatus
from infrastructure.serving import freetoken_metal_kv_tokens


# Options forwarded to the macOS agent, besides ``model`` and ``extra_args``.
RUNTIME_OPTIONS = {
    "metal-llamacpp": ("context_length", "gpu_layers", "threads"),
    "freetoken-metal": ("context_length", "max_running_requests"),
}


class MLXProvider(Provider):
    def __init__(self, config):
        super().__init__(config)
        model_key = "model_path" if config.type == "metal-llamacpp" else "model"
        self.model = str(config.options.get(model_key, ""))
        if not self.model:
            raise ProviderError(f"{config.type} provider requires {model_key}")
        default_host = "host.docker.internal" if Path("/.dockerenv").exists() else "127.0.0.1"
        self.agent_url = str(config.options.get("agent_url") or os.getenv(
            "BENCHLAB_MLX_AGENT_URL", f"http://{default_host}:8877"
        )).rstrip("/")
        self.token = os.getenv("BENCHLAB_MLX_AGENT_TOKEN", "")
        self.server_id = None
        self.resource_info = None
        self.runtime_version = None

    def api_key(self):
        return self.token or None

    def harness_model_args(self, model):
        # lm-eval reads the key from OPENAI_API_KEY, avoiding command/result logs.
        return super().harness_model_args(model).rsplit(",api_key=", 1)[0]

    def _agent_request(self, method, path, **kwargs):
        try:
            timeout = kwargs.pop("timeout", 10)
            response = httpx.request(method, self.agent_url + path,
                                     headers={"Authorization": f"Bearer {self.token}"},
                                     timeout=timeout, **kwargs)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            try:
                detail = exc.response.json().get("error", exc.response.text)
            except ValueError:
                detail = exc.response.text
            raise ProviderError(f"MLX agent error: {detail}") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"MLX agent unavailable at {self.agent_url}: {exc}") from exc

    def start(self):
        if not self.token:
            raise ProviderError("Set BENCHLAB_MLX_AGENT_TOKEN in both the backend and macOS agent")
        self.status = ProviderStatus.STARTING
        data = {
            "runtime": self.config.type,
            "model": self.model,
            "extra_args": self.config.options.get("extra_args", []),
        }
        for key in RUNTIME_OPTIONS.get(self.config.type, ()):
            if key in self.config.options:
                data[key] = self.config.options[key]
        options = self.config.options
        is_ftm = self.config.type == "freetoken-metal"
        users, prefix_cache, context = self._serving_settings(
            self.config.type,
            option_users=options.get("max_running_requests") if is_ftm else None,
            option_context=int(options.get("context_length", 4096))
            if self.config.type == "metal-llamacpp" else None,
        )
        # The agent never reads the serving environment variables: the backend
        # resolves them so both sides always agree.
        data["prefix_cache"] = prefix_cache
        if users is not None:
            data["max_concurrent_users"] = users
            if is_ftm:
                data["max_running_requests"] = users
        if context is not None:
            if self.config.type == "metal-llamacpp":
                data["context_length"] = context  # per user; the agent scales it by users
            elif is_ftm:
                data["context_length"] = freetoken_metal_kv_tokens(context, users)
        response = self._agent_request("POST", "/servers", json=data)
        self.server_id = response["id"]
        self.resource_info = response.get("resources")
        self.runtime_version = response.get("runtime_version")

    def stop(self):
        self.status = ProviderStatus.STOPPING
        if self.server_id:
            self._agent_request("DELETE", f"/servers/{self.server_id}")
            self.server_id = None
        self.status = ProviderStatus.STOPPED

    def _health_check(self):
        try:
            response = httpx.get(f"{self.endpoint()}/models", headers=self._headers(), timeout=3)
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def wait_until_ready(self, timeout=1800.0, poll_interval=2.0):
        timeout = float(self.config.options.get("ready_timeout_seconds", timeout))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self._agent_request("GET", f"/servers/{self.server_id}")
            if not status["running"]:
                self.status = ProviderStatus.ERROR
                raise ProviderError(f"{self.config.type} server exited ({status['returncode']}):\n{status['logs']}")
            if self._health_check():
                break
            time.sleep(poll_interval)
        else:
            self.status = ProviderStatus.ERROR
            raise ProviderError(f"{self.config.type} server did not start within {timeout}s.\n{self.logs()}")

        # mlx-lm can load models lazily; do this before timing any benchmark.
        try:
            response = httpx.post(
                f"{self.endpoint()}/chat/completions", headers=self._headers(),
                json={"model": self.model, "messages": [{"role": "user", "content": "Hello"}],
                      "max_tokens": 1},
                timeout=max(1.0, deadline - time.monotonic()),
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            self.status = ProviderStatus.ERROR
            detail = exc.response.text if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            raise ProviderError(f"{self.config.type} model warmup failed: {detail}\n{self.logs()}") from exc
        self.status = ProviderStatus.READY

    def endpoint(self):
        return f"{self.agent_url}/servers/{self.server_id}/v1"

    def list_models(self):
        return [ModelInfo(id=self.model, name=self.model)]

    def memory_sample(self):
        if not self.server_id:
            return None
        try:
            return self._agent_request("GET", f"/servers/{self.server_id}/memory", timeout=2)
        except ProviderError:
            return None

    def logs(self, tail=200):
        if not self.server_id:
            return ""
        output = self._agent_request("GET", f"/servers/{self.server_id}").get("logs", "")
        return "\n".join(output.splitlines()[-tail:])
