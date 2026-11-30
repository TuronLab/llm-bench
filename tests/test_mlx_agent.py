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
    monkeypatch.delenv("MAX_CONCURRENT_USERS", raising=False)
    monkeypatch.delenv("ENABLE_PREFIX_CACHE", raising=False)
    monkeypatch.delenv("MAX_CONTEXT_LENGTH", raising=False)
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
    expected = {"runtime": runtime, "model": "example", "extra_args": ["--some-option", "value"],
                "prefix_cache": False}
    if runtime == "metal-llamacpp":
        expected.update(context_length=2048, gpu_layers=42, threads=4)
    if runtime == "freetoken-metal":
        expected.update(context_length=2048, max_running_requests=4, max_concurrent_users=4)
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
    # The prefix cache is off unless the request turns it on.
    assert command[11:14] == ["--no-cache-prompt", "-cram", "0"]
    assert command[14:17] == ["--host", "127.0.0.1", "--port"]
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


@pytest.fixture
def runtime_popen(monkeypatch, tmp_path):
    from unittest.mock import Mock

    import infrastructure.mlx_agent as native_agent

    process = Mock()
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(native_agent.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(native_agent.subprocess, "Popen", popen)
    monkeypatch.setattr(native_agent.subprocess, "check_output", lambda *a, **k: "version: test\n")
    monkeypatch.setattr(native_agent.importlib.metadata, "version", lambda _: "1.0")
    monkeypatch.setattr(native_agent, "host_resources", lambda: {})
    return popen


def _started_command(popen, data):
    manager = ServerManager()
    manager.start(data)
    manager.close()
    return popen.call_args.args[0]


def test_metal_llamacpp_scales_context_and_slots_with_concurrent_users(tmp_path, runtime_popen):
    model = tmp_path / "model.gguf"
    model.touch()
    command = _started_command(runtime_popen, {
        "runtime": "metal-llamacpp", "model": str(model), "context_length": 2048,
        "max_concurrent_users": 50, "prefix_cache": True})
    assert command[command.index("--ctx-size") + 1] == str(2048 * 50)
    assert command[command.index("-np") + 1] == "50"
    assert "-kvu" in command
    assert "--no-cache-prompt" not in command


def test_vllm_mlx_batches_for_every_user_and_disables_prefix_cache(runtime_popen):
    command = _started_command(runtime_popen, {
        "runtime": "vllm_mlx", "model": "org/model", "max_concurrent_users": 64})
    assert "--continuous-batching" in command
    for flag in ("--max-num-seqs", "--prefill-batch-size", "--completion-batch-size"):
        assert command[command.index(flag) + 1] == "64"
    assert "--disable-prefix-cache" in command


def test_mlx_lm_decodes_every_user_and_shrinks_prompt_cache(runtime_popen):
    command = _started_command(runtime_popen, {
        "runtime": "mlx_lm", "model": "org/model", "max_concurrent_users": 64,
        "extra_args": ["--prompt-cache-size", "8"]})
    assert command[command.index("--decode-concurrency") + 1] == "64"
    # extra_args come last, so an explicit user choice still wins.
    assert command[-2:] == ["--prompt-cache-size", "8"]


def test_agent_leaves_concurrency_untouched_when_not_requested(runtime_popen):
    command = _started_command(runtime_popen, {"runtime": "mlx_lm", "model": "org/model"})
    assert "--decode-concurrency" not in command
    assert command[command.index("--prompt-cache-size") + 1] == "1"


def test_agent_rejects_invalid_serving_settings(runtime_popen):
    manager = ServerManager()
    with pytest.raises(ValueError, match="max_concurrent_users"):
        manager.start({"runtime": "mlx_lm", "model": "m", "max_concurrent_users": 0})
    with pytest.raises(ValueError, match="prefix_cache"):
        manager.start({"runtime": "mlx_lm", "model": "m", "prefix_cache": "yes"})
    runtime_popen.assert_not_called()


def test_provider_sends_environment_settings_to_the_agent(agent, monkeypatch):
    url, requests, _ = agent
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "50")
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "true")
    provider = MLXProvider(ProviderConfig(name="t", type="freetoken-metal",
                                          options={"model": "example", "agent_url": url,
                                                   "max_running_requests": 2}))
    provider.start()
    assert requests[0]["max_concurrent_users"] == 50
    assert requests[0]["max_running_requests"] == 50  # the environment wins over the option
    assert requests[0]["prefix_cache"] is True
    assert provider.serving_info == {"max_concurrent_users": 50,
                                     "max_context_length": "provider default", "prefix_cache": "enabled"}


def test_provider_keeps_its_own_concurrency_option_when_the_environment_is_unset(agent, monkeypatch):
    url, requests, _ = agent
    monkeypatch.delenv("MAX_CONCURRENT_USERS", raising=False)
    provider = MLXProvider(ProviderConfig(name="t", type="freetoken-metal",
                                          options={"model": "example", "agent_url": url,
                                                   "max_running_requests": 2}))
    provider.start()
    assert requests[0]["max_running_requests"] == 2
    assert requests[0]["max_concurrent_users"] == 2
    assert provider.serving_info["max_concurrent_users"] == 2


def test_provider_reports_invalid_environment_values(agent, monkeypatch):
    url, requests, _ = agent
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "many")
    provider = MLXProvider(ProviderConfig(name="t", type="mlx_lm", options={"model": "x", "agent_url": url}))
    with pytest.raises(ProviderError, match="MAX_CONCURRENT_USERS"):
        provider.start()
    assert requests == []


def test_provider_turns_the_context_variable_into_agent_kv_sizes(agent, monkeypatch):
    url, requests, _ = agent
    monkeypatch.setenv("MAX_CONTEXT_LENGTH", "4096")
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "50")
    for runtime, options in (("freetoken-metal", {"model": "example"}),
                             ("metal-llamacpp", {"model_path": "/m/model.gguf", "context_length": 1024}),
                             ("mlx_lm", {"model": "example"})):
        provider = MLXProvider(ProviderConfig(name="t", type=runtime, options={**options, "agent_url": url}))
        provider.start()
    ftm, metal, mlx = requests
    assert ftm["context_length"] == 4096 * 50  # total KV tokens: every user keeps its context
    assert metal["context_length"] == 4096  # per user; the agent multiplies by users
    assert "context_length" not in mlx
    assert provider.serving_info["max_context_length"] == "not configurable (no context flag)"
