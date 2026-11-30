"""Integration tests for text, long-context, and vision load-test modes."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.runner.load_testing_runner import run_load_testing_test
from infrastructure.providers.base import ModelInfo, Provider, ProviderConfig, ProviderStatus
from infrastructure.storage.schemas import LoadTestingConfig, LoadTestingModeConfig


_DEFAULT_EVENTS = (
    {"choices": [{"delta": {"content": "fake"}}]},
    {"choices": [], "usage": {"completion_tokens": 1}},
)


class _FakeOpenAIHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    # Events streamed back; a float is a pause in seconds before the next one.
    events: tuple = _DEFAULT_EVENTS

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
        for event in self.__class__.events:
            if isinstance(event, float):
                time.sleep(event)
                continue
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
    _FakeOpenAIHandler.events = _DEFAULT_EVENTS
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


def _run_load(fake_server):
    provider = _FakeProvider(fake_server, vision_capable=True)
    config = LoadTestingConfig(
        concurrent_users=[1], modes=[LoadTestingModeConfig(name="load", input="Hello")]
    )
    return run_load_testing_test(provider, "fake-vision", config, 1, config.modes[0]).metrics


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_ttft_reasoning_is_the_first_token_and_ttft_is_the_first_visible_one(fake_server, field):
    _FakeOpenAIHandler.events = (
        {"choices": [{"delta": {field: "thinking"}}]},
        0.3,
        {"choices": [{"delta": {"content": "answer"}}]},
        {"choices": [], "usage": {"completion_tokens": 10}},
    )

    metrics = _run_load(fake_server)

    assert metrics["reasoning_separated"] is True
    assert metrics["ttft_reasoning_p50_seconds"] < 0.25
    assert metrics["ttft_p50_seconds"] >= 0.3
    assert metrics["ttft_reasoning_p50_seconds"] < metrics["ttft_p50_seconds"]


def test_generation_speed_counts_from_the_first_reasoning_token(fake_server):
    _FakeOpenAIHandler.events = (
        {"choices": [{"delta": {"reasoning_content": "thinking"}}]},
        0.3,
        {"choices": [{"delta": {"content": "answer"}}]},
        {"choices": [], "usage": {"completion_tokens": 30}},
    )

    metrics = _run_load(fake_server)

    # 30 tokens over at least 0.3 s: counting from the visible token would
    # attribute the thinking tokens to a near-zero window and inflate the rate.
    assert metrics["perceived_tokens_per_second_mean"] <= 30 / 0.3 + 1


def test_both_ttfts_match_when_reasoning_is_not_separated(fake_server):
    metrics = _run_load(fake_server)

    assert metrics["reasoning_separated"] is False
    assert metrics["ttft_reasoning_p50_seconds"] == pytest.approx(metrics["ttft_p50_seconds"], abs=0.05)


def test_reasoning_only_responses_still_report_a_reasoning_ttft(fake_server):
    _FakeOpenAIHandler.events = (
        {"choices": [{"delta": {"reasoning_content": "still thinking when max_tokens ran out"}}]},
        {"choices": [], "usage": {"completion_tokens": 7}},
    )

    metrics = _run_load(fake_server)

    assert metrics["ttft_reasoning_p50_seconds"] is not None
    assert metrics["ttft_p50_seconds"] is None


def test_empty_reasoning_deltas_do_not_start_the_clock(fake_server):
    _FakeOpenAIHandler.events = (
        {"choices": [{"delta": {"reasoning_content": "", "content": None}}]},
        0.3,
        {"choices": [{"delta": {"reasoning_content": None, "content": "answer"}}]},
        {"choices": [], "usage": {"completion_tokens": 1}},
    )

    metrics = _run_load(fake_server)

    assert metrics["reasoning_separated"] is False
    assert metrics["ttft_reasoning_p50_seconds"] >= 0.3


def test_estimated_tokens_include_reasoning_text(fake_server):
    _FakeOpenAIHandler.events = (
        {"choices": [{"delta": {"reasoning_content": "one two three"}}]},
        {"choices": [{"delta": {"content": "four five"}}]},
    )

    metrics = _run_load(fake_server)

    assert metrics["tokens_estimated"] is True
    assert metrics["output_tokens"] == 5
