import json
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from infrastructure.mlx_agent import ServerManager, handler_for
from infrastructure.providers.base import ProviderConfig, ProviderError
from infrastructure.providers.mlx_provider import MLXProvider


class FakeModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b'{"data":[{"id":"example"}]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if payload.get("stream") else "application/json")
        self.end_headers()
        if payload.get("stream"):
            self.wfile.write(b"data: first\n\n")
            self.wfile.flush()
            time.sleep(0.4)
            self.wfile.write(b"data: second\n\n")
        else:
            self.wfile.write(b'{"choices": []}')


@pytest.fixture
def agent(monkeypatch):
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeModelHandler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    manager = ServerManager()
    log = tempfile.TemporaryFile(mode="w+")
    requests = []

    class Process:
        def poll(self):
            return None

    def start(data):
        requests.append(data)
        manager.servers["test"] = {"process": Process(), "port": upstream.server_port, "log": log}
        return {"id": "test", "resources": {"cpu": "host"}, "runtime_version": "test"}

    def stop(server_id):
        manager.servers.pop(server_id, None)

    monkeypatch.setattr(manager, "start", start)
    monkeypatch.setattr(manager, "stop", stop)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(manager, "test-secret"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("BENCHLAB_MLX_AGENT_TOKEN", "test-secret")
    yield f"http://127.0.0.1:{server.server_port}", requests, manager
    server.shutdown()
    server.server_close()
    upstream.shutdown()
    upstream.server_close()
    log.close()


@pytest.mark.parametrize("runtime", ["mlx_lm", "vllm_mlx", "metal-llamacpp", "freetoken-metal"])
def test_provider_lifecycle_and_streaming(agent, runtime):
    url, requests, manager = agent
    model_key = "model_path" if runtime == "metal-llamacpp" else "model"
    options = {model_key: "example", "agent_url": url, "extra_args": ["--some-option", "value"]}
    if runtime == "metal-llamacpp":
        options.update(context_length=2048, gpu_layers=42, threads=4)
    if runtime == "freetoken-metal":
        options.update(context_length=2048, max_running_requests=4)
    provider = MLXProvider(ProviderConfig(name="test", type=runtime, options=options))
    provider.start()
    provider.wait_until_ready(poll_interval=0.01)
    expected = {"runtime": runtime, "model": "example", "extra_args": ["--some-option", "value"]}
    if runtime == "metal-llamacpp":
        expected.update(context_length=2048, gpu_layers=42, threads=4)
    if runtime == "freetoken-metal":
        expected.update(context_length=2048, max_running_requests=4)
    assert requests == [expected]
    assert provider.resource_info == {"cpu": "host"}
    assert "test-secret" not in provider.harness_model_args("example")
    with httpx.stream("POST", provider.endpoint() + "/chat/completions",
                      headers={"Authorization": "Bearer test-secret"},
                      json={"stream": True}) as response:
        chunks = response.iter_lines()
        assert next(chunks) == "data: first"
        assert "data: second" in list(chunks)
    provider.stop()
    assert not manager.servers


def test_agent_authentication_and_reserved_flags(agent):
    url, _, _ = agent
    assert httpx.post(url + "/servers", json={}).status_code == 401
    with pytest.raises(ValueError, match="cannot override"):
        ServerManager().start({"runtime": "mlx_lm", "model": "example", "extra_args": ["--host=0.0.0.0"]})
    with pytest.raises(ProviderError, match="Unauthorized"):
        p = MLXProvider(ProviderConfig(name="test", type="mlx_lm", options={"model": "x", "agent_url": url}))
        p.token = "incorrect"
        p.start()


def test_metal_llamacpp_command_and_model_selection(tmp_path, monkeypatch):
    from unittest.mock import Mock

    import infrastructure.mlx_agent as native_agent

    model = tmp_path / "model.gguf"
    model.touch()
    process = Mock()
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(native_agent.shutil, "which", lambda _: "/bin/llama-server")
    monkeypatch.setattr(native_agent.subprocess, "Popen", popen)
    monkeypatch.setattr(native_agent.subprocess, "check_output", lambda *args, **kwargs: "version: test\n")
    monkeypatch.setattr(native_agent, "host_resources", lambda: {})
    manager = ServerManager()
    response = manager.start({"runtime": "metal-llamacpp", "model": str(model), "threads": 3})
    command = popen.call_args.args[0]
    assert command[:9] == ["/bin/llama-server", "--model", str(model), "--alias", str(model),
                            "--ctx-size", "4096", "--n-gpu-layers", "999"]
    assert command[9:11] == ["--threads", "3"]
    assert command[11:14] == ["--host", "127.0.0.1", "--port"]
    assert response["runtime_version"] == "version: test"
    manager.close()

    for flag in ("--model", "-m", "--alias", "-a", "--hf-repo", "-hfr", "--models-dir"):
        with pytest.raises(ValueError, match="cannot override"):
            manager.start({"runtime": "metal-llamacpp", "model": str(model), "extra_args": [flag, "other"]})
    with pytest.raises(ValueError, match="absolute path"):
        manager.start({"runtime": "metal-llamacpp", "model": "relative.gguf"})


@pytest.fixture
def ftm_popen(monkeypatch, tmp_path):
    from unittest.mock import Mock

    import infrastructure.mlx_agent as native_agent

    process = Mock()
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(native_agent.shutil, "which", lambda _: "/bin/ftm")
    monkeypatch.setattr(native_agent.subprocess, "Popen", popen)
    monkeypatch.setattr(native_agent.subprocess, "check_output",
                        lambda *args, **kwargs: "ftmetal version 0.0.1\n")
    monkeypatch.setattr(native_agent, "host_resources", lambda: {})
    monkeypatch.setenv("BENCHLAB_MLX_MODELS_DIR", str(tmp_path / "hub"))
    monkeypatch.setenv("FTMETAL_API_KEY", "must-not-reach-ftm")
    return popen


def test_freetoken_metal_command_for_checkpoint_directory(tmp_path, ftm_popen):
    checkpoint = tmp_path / "Qwen-MLX"
    checkpoint.mkdir()
    manager = ServerManager()
    response = manager.start({"runtime": "freetoken-metal", "model": str(checkpoint),
                              "max_running_requests": 4, "context_length": 8192,
                              "extra_args": ["--moe-strategy", "offload"]})
    command = ftm_popen.call_args.args[0]
    assert command[:6] == ["/bin/ftm", "serve", "--model", str(checkpoint),
                           "--served-model-name", str(checkpoint)]
    assert command[6:10] == ["--max-running-requests", "4", "--num-token", "8192"]
    assert command[10:13] == ["--host", "127.0.0.1", "--port"]
    assert command[-2:] == ["--moe-strategy", "offload"]
    assert "FTMETAL_API_KEY" not in ftm_popen.call_args.kwargs["env"]
    assert response["runtime_version"] == "ftmetal version 0.0.1"
    manager.close()


def test_freetoken_metal_resolves_cached_huggingface_snapshot(tmp_path, ftm_popen):
    repo = tmp_path / "hub" / "models--org--model"
    old, current = repo / "snapshots" / "old", repo / "snapshots" / "current"
    for snapshot in (old, current):
        snapshot.mkdir(parents=True)
        (snapshot / "config.json").write_text("{}")
    (repo / "refs").mkdir()
    (repo / "refs" / "main").write_text("current")
    manager = ServerManager()
    manager.start({"runtime": "freetoken-metal", "model": "org/model"})
    command = ftm_popen.call_args.args[0]
    assert command[3] == str(current)
    assert command[5] == "org/model"
    manager.close()


def test_freetoken_metal_rejects_invalid_requests(tmp_path, ftm_popen):
    manager = ServerManager()
    with pytest.raises(ValueError, match="not in the agent's Hugging Face cache"):
        manager.start({"runtime": "freetoken-metal", "model": "org/missing"})
    with pytest.raises(ValueError, match="not a directory"):
        manager.start({"runtime": "freetoken-metal", "model": str(tmp_path / "missing")})
    with pytest.raises(ValueError, match="absolute checkpoint directory"):
        manager.start({"runtime": "freetoken-metal", "model": "relative-dir"})
    with pytest.raises(ValueError, match="positive integer"):
        manager.start({"runtime": "freetoken-metal", "model": str(tmp_path), "max_running_requests": 0})
    for flag in ("--model-path", "--api-key", "--served-model-name=x"):
        with pytest.raises(ValueError, match="cannot override"):
            manager.start({"runtime": "freetoken-metal", "model": str(tmp_path), "extra_args": [flag, "x"]})
    ftm_popen.assert_not_called()
