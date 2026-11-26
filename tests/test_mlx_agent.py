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


@pytest.mark.parametrize("runtime", ["mlx_lm", "vllm_mlx"])
def test_provider_lifecycle_and_streaming(agent, runtime):
    url, requests, manager = agent
    provider = MLXProvider(ProviderConfig(name="test", type=runtime, options={
        "model": "example", "agent_url": url, "extra_args": ["--some-option", "value"]
    }))
    provider.start()
    provider.wait_until_ready(poll_interval=0.01)
    assert requests == [{"runtime": runtime, "model": "example", "extra_args": ["--some-option", "value"]}]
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
