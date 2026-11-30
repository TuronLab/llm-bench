"""Integration tests for text, long-context, and vision load-test modes."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.runner.load_testing_runner import run_load_testing_test
from infrastructure.providers.base import ModelInfo, Provider, ProviderConfig, ProviderStatus
from infrastructure.storage.schemas import LoadTestingConfig, LoadTestingModeConfig


class _FakeOpenAIHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def do_GET(self):  # noqa: N802 - HTTP handler interface
        if self.path == "/v1/models":
            self._json({"data": [{"id": "fake-vision", "capabilities": {"vision": True}}]})
            return
        self.send_error(404)

    def do_POST(self):  # noqa: N802 - HTTP handler interface
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        length = int(self.headers["Content-Length"])
        self.__class__.requests.append(json.loads(self.rfile.read(length)))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in (
            {"choices": [{"delta": {"content": "fake"}}]},
            {"choices": [], "usage": {"completion_tokens": 1}},
        ):
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, *_args):
        pass

    def _json(self, body):
        encoded = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class _FakeProvider(Provider):
    def __init__(self, endpoint: str, vision_capable: bool):
        super().__init__(
            ProviderConfig(name="fake", type="openai_compatible", options={"endpoint": endpoint})
        )
        self._endpoint = endpoint
        self._vision_capable = vision_capable

    def start(self):
        self.status = ProviderStatus.READY

    def stop(self):
        self.status = ProviderStatus.STOPPED

    def _health_check(self):
        return True

    def list_models(self):
        return [ModelInfo(id="fake-vision", name="fake-vision")]

    def endpoint(self):
        return self._endpoint

    def vision_compatibility(self, _model):
        return self._vision_capable, "fake capability check"


@pytest.fixture
def fake_server():
    _FakeOpenAIHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpenAIHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    thread.join()


def test_named_text_and_long_context_modes_stream_metrics(fake_server):
    provider = _FakeProvider(fake_server, vision_capable=True)
    config = LoadTestingConfig(
        concurrent_users=[1],
        modes=[
            LoadTestingModeConfig(name="load", input="hello"),
            LoadTestingModeConfig(name="long-context", input="context", input_repetitions=3),
        ],
    )

    for mode in config.modes:
        result = run_load_testing_test(provider, "fake-vision", config, 1, mode)
        assert result.mode == mode.name
        assert result.status == "Completed"
        assert result.metrics["successful_requests"] == 1

    assert "Context segment 3 of 3" in _FakeOpenAIHandler.requests[-1]["messages"][0]["content"]


def test_incompatible_vision_mode_never_sends_an_image_request(fake_server):
    provider = _FakeProvider(fake_server, vision_capable=False)
    config = LoadTestingConfig(
        concurrent_users=[1],
        modes=[
            LoadTestingModeConfig(
                name="vision",
                input="Describe this image.",
                image="file://./experiments/assets/lena.png",
            ),
        ],
    )

    result = run_load_testing_test(provider, "fake-vision", config, 1, config.modes[0])

    assert result.status == "Incompatible"
    assert result.metrics["errors"] == ["Incompatible: fake capability check"]
    assert _FakeOpenAIHandler.requests == []


def test_compatible_vision_mode_streams_the_standard_metrics(fake_server):
    provider = _FakeProvider(fake_server, vision_capable=True)
    config = LoadTestingConfig(
        concurrent_users=[1],
        modes=[
            LoadTestingModeConfig(
                name="vision",
                input="Describe this image.",
                image="file://./experiments/assets/lena.png",
            ),
        ],
    )

    result = run_load_testing_test(provider, "fake-vision", config, 1, config.modes[0])

    assert result.status == "Completed"
    assert result.metrics["successful_requests"] == 1
    content = _FakeOpenAIHandler.requests[0]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "Describe this image."}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_result_metadata_records_the_serving_settings(fake_server):
    provider = _FakeProvider(fake_server, vision_capable=True)
    provider.serving_info = {"max_concurrent_users": 50, "prefix_cache": "disabled"}
    config = LoadTestingConfig(
        concurrent_users=[1], modes=[LoadTestingModeConfig(name="load", input="Hello")]
    )

    result = run_load_testing_test(provider, "fake-vision", config, 1, config.modes[0])

    assert result.metadata["extra_conf"]["max_concurrent_users"] == 50
    assert result.metadata["extra_conf"]["prefix_cache"] == "disabled"


def test_result_metadata_omits_serving_settings_for_unmanaged_providers(fake_server):
    provider = _FakeProvider(fake_server, vision_capable=True)
    config = LoadTestingConfig(
        concurrent_users=[1], modes=[LoadTestingModeConfig(name="load", input="Hello")]
    )

    result = run_load_testing_test(provider, "fake-vision", config, 1, config.modes[0])

    assert "max_concurrent_users" not in result.metadata["extra_conf"]
