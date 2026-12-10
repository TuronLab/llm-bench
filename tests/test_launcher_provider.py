"""The generic launcher provider, driven against a real (fake) server process."""

import os
import shlex
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from infrastructure.providers import docker_cli, launcher_provider
from infrastructure.providers.base import ProviderConfig, ProviderError, ProviderStatus
from infrastructure.providers.launcher_provider import LauncherProvider, match_served_id
from infrastructure.providers.launcher_templates import LauncherTemplate

FAKE_SERVER = str(Path(__file__).with_name("fake_openai_server.py"))
FAST = {"timeout": 20, "poll_interval": 0.05}


def _command(extra: str = "") -> str:
    base = shlex.join([sys.executable, FAKE_SERVER])
    return f"{base} --port {{port}} --model-id {{model}} {extra}".strip()


def _provider(extra_command="", launcher=None, **options):
    template = LauncherTemplate(**{"name": "fake", "command": _command(extra_command), **(launcher or {})})
    config = ProviderConfig(name="fake", type="fake", options={"model": "org/m", **options},
                            template=template)
    return LauncherProvider(config)


@pytest.fixture(autouse=True)
def clean_serving_environment(monkeypatch):
    for name in ("MAX_CONCURRENT_USERS", "ENABLE_PREFIX_CACHE", "MAX_CONTEXT_LENGTH", "MAX_MEMORY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def running():
    """Start providers and always stop them, even when an assertion fails."""
    started = []

    def start(provider):
        started.append(provider)
        provider.start()
        provider.wait_until_ready(**FAST)
        return provider

    yield start
    for provider in started:
        provider.stop()


# -- lifecycle --------------------------------------------------------------


def test_starts_a_server_waits_for_readiness_and_stops_it(running):
    provider = running(_provider())
    assert provider.status is ProviderStatus.READY
    assert provider.endpoint().startswith("http://127.0.0.1:")
    assert httpx.get(f"{provider.endpoint()}/models").json()["data"][0]["id"] == "org/m"
    pid = provider._process.pid
    provider.stop()
    assert provider.status is ProviderStatus.STOPPED
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_each_provider_gets_its_own_free_port(running):
    first, second = running(_provider()), running(_provider())
    assert first.endpoint() != second.endpoint()


def test_lists_the_models_the_server_reports(running):
    provider = running(_provider())
    assert [model.id for model in provider.list_models()] == ["org/m"]


def test_a_server_that_exits_before_it_is_ready_reports_its_output():
    provider = _provider("--exit-code 3")
    provider.start()
    with pytest.raises(ProviderError, match="crashing on purpose"):
        provider.wait_until_ready(**FAST)
    assert provider.status is ProviderStatus.ERROR
    provider.stop()


def test_a_server_that_never_answers_times_out_with_its_logs():
    provider = _provider("--never-ready", ready_timeout_seconds=0.5)
    provider.start()
    with pytest.raises(ProviderError, match="did not become ready"):
        provider.wait_until_ready(poll_interval=0.05)
    provider.stop()


def test_health_path_comes_from_the_template(running):
    provider = running(_provider(launcher={"health_path": "/health"}))
    assert provider.status is ProviderStatus.READY


def test_stop_without_start_is_harmless():
    _provider().stop()


# -- preflight --------------------------------------------------------------


def test_a_missing_executable_says_how_to_install_it():
    provider = _provider(launcher={"requires": ["definitely-not-installed-xyz"],
                                   "install_hint": "brew install xyz"})
    with pytest.raises(ProviderError, match="definitely-not-installed-xyz.*brew install xyz"):
        provider.start()
    assert provider.status is ProviderStatus.ERROR


def test_a_busy_fixed_port_is_reported_instead_of_attaching_to_the_other_server():
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        provider = _provider(launcher={"port": port})
        with pytest.raises(ProviderError, match=f"Port {port} is already in use"):
            provider.start()


def test_a_fixed_port_is_used_when_free(running):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    provider = running(_provider(launcher={"port": port}))
    assert provider.endpoint() == f"http://127.0.0.1:{port}/v1"


def test_an_unlaunchable_command_is_a_provider_error():
    template = LauncherTemplate(name="x", command="definitely-not-installed-xyz --port {port}")
    provider = LauncherProvider(ProviderConfig(name="x", type="x", options={}, template=template))
    with pytest.raises(ProviderError, match="definitely-not-installed-xyz"):
        provider.start()


def test_an_option_that_cannot_be_rendered_is_a_provider_error_not_a_crash():
    """Options normally arrive validated; a bad one that gets here must still fail only its own jobs."""
    provider = _provider(extra_args=5)

    with pytest.raises(ProviderError, match="extra_args|command"):
        provider.start()
    assert provider.status == ProviderStatus.ERROR


# -- serving settings -------------------------------------------------------


def test_serving_environment_becomes_flags_and_is_recorded(monkeypatch, running):
    monkeypatch.setenv("MAX_CONCURRENT_USERS", "7")
    provider = running(_provider(launcher={"command": _command("{serving_flags}"), "serving": "vllm"}))
    logs = provider.logs()
    assert "--max-num-seqs 7" in logs
    assert "--no-enable-prefix-caching" in logs
    assert provider.serving_info == {"max_concurrent_users": 7, "max_context_length": "provider default",
                                     "prefix_cache": "disabled", "memory_limit": "none"}


def test_the_option_is_used_when_the_environment_is_unset(running):
    provider = running(_provider(
        launcher={"command": _command("{serving_flags}"), "serving": "vllm"},
        max_concurrent_users=3, context_length=2048))
    assert "--max-num-seqs 3" in provider.logs()
    assert "--max-model-len 2048" in provider.logs()


def test_the_environment_wins_over_the_option(monkeypatch, running):
    monkeypatch.setenv("MAX_CONTEXT_LENGTH", "8192")
    provider = running(_provider(
        launcher={"command": _command("{serving_flags}"), "serving": "vllm"}, context_length=2048))
    assert "--max-model-len 8192" in provider.logs()
    assert provider.serving_info["max_context_length"] == 8192


def test_an_invalid_serving_environment_fails_before_anything_is_launched(monkeypatch):
    monkeypatch.setenv("ENABLE_PREFIX_CACHE", "maybe")
    provider = _provider(launcher={"serving": "vllm"})
    with pytest.raises(ProviderError, match="ENABLE_PREFIX_CACHE"):
        provider.start()
    assert provider._process is None


def test_a_server_without_a_serving_family_records_nothing(running):
    assert running(_provider()).serving_info is None


# -- memory -----------------------------------------------------------------


def test_memory_covers_the_launched_process_and_vanishes_when_it_stops(running):
    provider = running(_provider())
    sample = provider.memory_sample()
    assert sample["memory_bytes"] > 0
    provider.stop()
    assert provider.memory_sample() is None


def test_memory_type_can_be_declared(running):
    provider = running(_provider(memory_type="separate"))
    assert provider.memory_sample()["type"] == "Separate"


# -- docker launches --------------------------------------------------------


@pytest.fixture
def fake_docker(monkeypatch):
    calls = []
    monkeypatch.setattr(docker_cli, "docker_available", lambda: True)
    monkeypatch.setattr(docker_cli, "remove_container", lambda name: calls.append(("rm", name)))
    monkeypatch.setattr(docker_cli, "container_memory",
                        lambda name: {"memory_bytes": 123, "gpu_bytes": None, "type": "Unknown",
                                      "source": "container_process_rss"})
    return calls


def test_a_docker_launch_is_measured_through_its_container(fake_docker, running):
    provider = running(_provider("--label {container_name}"))
    assert provider.memory_sample()["memory_bytes"] == 123
    name = provider._container_name
    assert name.startswith("benchlab-fake-")
    assert ("rm", name) in fake_docker  # a stale container of that name is cleared first


def test_stopping_a_docker_launch_removes_its_container(fake_docker, running):
    provider = running(_provider("--label {container_name}"))
    name = provider._container_name
    fake_docker.clear()
    provider.stop()
    assert fake_docker == [("rm", name)]


def test_docker_must_be_running_for_a_docker_launch(monkeypatch):
    monkeypatch.setattr(docker_cli, "docker_available", lambda: False)
    provider = _provider("--label {container_name}")
    with pytest.raises(ProviderError, match="Docker"):
        provider.start()


def test_a_bundled_image_is_built_when_the_template_asks_for_it(monkeypatch, fake_docker, running):
    built = []
    monkeypatch.setattr(docker_cli, "ensure_image_built", lambda image, dockerfile: built.append(image))
    launcher = {"docker_build": {"image": "bundled:1", "dockerfile": "infrastructure/docker/x.Dockerfile"}}
    running(_provider("--label {container_name}", launcher=launcher, image="bundled:1"))
    assert built == ["bundled:1"]


def test_a_custom_image_is_not_built(monkeypatch, fake_docker, running):
    built = []
    monkeypatch.setattr(docker_cli, "ensure_image_built", lambda image, dockerfile: built.append(image))
    launcher = {"docker_build": {"image": "bundled:1", "dockerfile": "infrastructure/docker/x.Dockerfile"}}
    running(_provider("--label {container_name}", launcher=launcher, image="mine:2"))
    assert built == []


# -- serving the right model ------------------------------------------------


@pytest.mark.parametrize("identifier,ids,single,expected", [
    ("org/m", ["org/m"], False, "org/m"),
    ("Org/M", ["org/m"], False, "org/m"),
    ("mlx-community/Foo-4bit", ["Foo-4bit", "Bar"], False, "Foo-4bit"),
    ("llama3.2", ["llama3.2:latest"], False, "llama3.2:latest"),
    # oMLX lists the directory it was given, which keeps the organisation: org--repo.
    ("alice/Chat-4bit", ["alice--Chat-4bit", "bob--Chat-4bit"], False, "alice--Chat-4bit"),
    ("bob/Chat-4bit", ["alice--Chat-4bit", "bob--Chat-4bit"], False, "bob--Chat-4bit"),
    ("unsloth/Qwen-GGUF:Q4_K_M", ["Qwen-GGUF"], False, "Qwen-GGUF"),
    # A server that holds one model serves it whatever it calls it...
    ("anything", ["only-one"], True, "only-one"),
    # ...but a shared server that lists a different model must not be mistaken for it.
    ("anything", ["only-one"], False, None),
    ("a", ["b", "c"], True, None),
    ("a", [], True, None),
    # Magnitude lists Hugging Face files as hf:<owner>/<repo>/<quant>/<file>.gguf.
    ("unsloth/Qwen-GGUF:UD-Q4_K_XL",
     ["hf:magnitudedev/Other-GGUF/NVFP4/o.gguf", "hf:unsloth/Qwen-GGUF/UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00001-of-00004.gguf"],
     False, "hf:unsloth/Qwen-GGUF/UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00001-of-00004.gguf"),
    ("hf:unsloth/Qwen-GGUF/Q4/q.gguf", ["hf:unsloth/Qwen-GGUF/Q4/q.gguf"], False, "hf:unsloth/Qwen-GGUF/Q4/q.gguf"),
    # Without a quantization two files match, which is ambiguous: no guess.
    ("unsloth/Qwen-GGUF", ["hf:unsloth/Qwen-GGUF/Q4/a.gguf", "hf:unsloth/Qwen-GGUF/Q8/b.gguf"], False, None),
    ("unsloth/Qwen-GGUF", ["hf:unsloth/Qwen-GGUF/Q4/a.gguf"], False, "hf:unsloth/Qwen-GGUF/Q4/a.gguf"),
    # A repository that merely starts with the same letters is a different one.
    ("unsloth/Qwen", ["hf:unsloth/Qwen-GGUF/Q4/a.gguf"], False, None),
    # A GGUF that is a single file is listed flat: the quantization is only in the file name.
    ("unsloth/Inkling-GGUF:UD-Q4_K_XL",
     ["hf:unsloth/Inkling-GGUF/Inkling-UD-Q8_K_XL.gguf", "hf:unsloth/Inkling-GGUF/Inkling-UD-Q4_K_XL.gguf"],
     False, "hf:unsloth/Inkling-GGUF/Inkling-UD-Q4_K_XL.gguf"),
    ("unsloth/Inkling-GGUF:Q4_K_XL", ["hf:unsloth/Inkling-GGUF/Inkling-UD-Q4_K_XL.gguf"], False,
     "hf:unsloth/Inkling-GGUF/Inkling-UD-Q4_K_XL.gguf"),
    # A quantization that is only the beginning of another one is a different file...
    ("unsloth/Inkling-GGUF:Q4_K", ["hf:unsloth/Inkling-GGUF/Inkling-Q4_K_M.gguf"], False, None),
    # ...the same name in another repository is not it...
    ("unsloth/Inkling-GGUF:Q4_K_M", ["hf:other/Inkling-GGUF/Inkling-Q4_K_M.gguf"], False, None),
    # ...and two files with that quantization are ambiguous: no guess.
    ("unsloth/Inkling-GGUF:Q4_K_M",
     ["hf:unsloth/Inkling-GGUF/a-Q4_K_M.gguf", "hf:unsloth/Inkling-GGUF/b-Q4_K_M.gguf"], False, None),
])
def test_served_ids_are_matched_to_the_requested_model(identifier, ids, single, expected):
    assert match_served_id(identifier, ids, allow_single=single) == expected


def test_the_served_name_is_resolved_from_the_server_listing(running):
    provider = running(_provider("--model-id Foo-4bit", model="mlx-community/Foo-4bit"))
    assert provider.served_model_name("mlx-community/Foo-4bit") == "Foo-4bit"


def test_a_model_the_shared_server_does_not_list_is_reported_with_what_it_does_list(running):
    provider = running(_provider("--model-id one", launcher={"multi_model": True}))
    with pytest.raises(ProviderError, match="not-there.*one"):
        provider.served_model_name("not-there")


def test_warm_up_sends_one_tiny_request_and_only_once_per_model(running):
    provider = running(_provider())
    provider.warmup_model("org/m")
    provider.warmup_model("org/m")
    root = provider.endpoint().removesuffix("/v1")
    assert httpx.get(f"{root}/_stats").json()["chat"] == 1


def test_warm_up_failure_is_a_provider_error(running):
    # Healthy on /health but without the chat endpoint under the template's base path.
    provider = running(_provider("--base-path /other", launcher={"health_path": "/health"}))
    with pytest.raises(ProviderError, match="failed to load"):
        provider.warmup_model("org/m")


# -- downloads after the server is up ---------------------------------------


def test_command_downloads_run_against_the_started_server(tmp_path, running):
    marker = tmp_path / "pulled.txt"
    download = (f"{shlex.quote(sys.executable)} -c "
                "\"import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2])\" "
                f"{shlex.quote(str(marker))} {{model}}")
    provider = running(_provider(launcher={"download": "command", "download_command": download,
                                           "multi_model": True}))
    provider.ensure_model("org/pulled")
    assert marker.read_text() == "org/pulled"


def test_downloads_can_be_switched_off(tmp_path, running):
    marker = tmp_path / "pulled.txt"
    download = f"{shlex.quote(sys.executable)} -c \"open({str(marker)!r}, 'w')\""
    provider = running(_provider(prepare_model=False, launcher={
        "download": "command", "download_command": download, "multi_model": True}))
    provider.ensure_model("org/pulled")
    assert not marker.exists()


# -- version ----------------------------------------------------------------


def test_the_runtime_version_is_read_from_a_python_package(running):
    provider = running(_provider(launcher={"version_package": "pytest"}))
    assert provider.runtime_version


def test_the_runtime_version_is_read_from_a_command(running):
    provider = running(_provider(launcher={
        "version_command": f"{shlex.quote(sys.executable)} -c \"print('server 9.9')\""}))
    assert provider.runtime_version == "server 9.9"


def test_a_missing_version_source_is_simply_unknown(running):
    provider = running(_provider(launcher={"version_command": "definitely-not-installed-xyz --version"}))
    assert provider.runtime_version is None


# -- vision -----------------------------------------------------------------


def test_ollama_vision_support_comes_from_its_show_endpoint(monkeypatch, running):
    provider = running(_provider(launcher={"vision_probe": "ollama"}))
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"capabilities": ["completion", "vision"]}))
    assert provider.vision_compatibility("org/m")[0] is True
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"capabilities": ["completion"]}))
    assert provider.vision_compatibility("org/m")[0] is False


def test_a_vision_declaration_in_the_options_wins(running):
    provider = running(_provider(vision_models=["org/m"]))
    assert provider.vision_compatibility("org/m")[0] is True


# -- secrets ----------------------------------------------------------------


def test_a_key_that_reaches_the_command_line_is_not_written_to_the_log(running, caplog):
    caplog.set_level("INFO")

    provider = running(_provider("--api-key {api_key}", launcher={"options": {"api_key": None}},
                                 api_key="sk-secret-123"))

    assert "sk-secret-123" not in caplog.text
    assert "--api-key ***" in caplog.text
    assert provider.api_key() == "sk-secret-123"


def test_a_value_read_from_the_environment_is_not_written_to_the_log_either(running, caplog):
    caplog.set_level("INFO")
    provider = _provider("--api-key {key}", launcher={"options": {"key": None}}, key="sk-env-value-1")
    provider.config.secret_values = ("sk-env-value-1",)

    running(provider)

    assert "sk-env-value-1" not in caplog.text
    assert "--api-key ***" in caplog.text


# -- memory limit -------------------------------------------------------------------------------

CAPPED = {"command": _command("{memory_flags}"), "memory_limit": "omlx", "serving": "omlx"}
UNCAPPABLE = {"command": _command(), "memory_limit_unsupported": "the fake server has no memory flag",
              "serving": "omlx"}


def test_a_limit_from_the_environment_reaches_the_command_and_the_results(monkeypatch, running):
    monkeypatch.setenv("MAX_MEMORY", "6GB")

    provider = running(_provider(launcher=CAPPED))

    assert "--memory-guard-gb 6" in provider.logs()
    assert provider.serving_info["memory_limit"] == "6GB (--memory-guard-gb 6)"


def test_the_provider_option_is_used_when_the_variable_is_unset_and_the_variable_wins(monkeypatch, running):
    option = running(_provider(launcher=CAPPED, memory_limit="4GB"))
    monkeypatch.setenv("MAX_MEMORY", "6GB")
    winner = running(_provider(launcher=CAPPED, memory_limit="4GB"))

    assert "--memory-guard-gb 4" in option.logs()
    assert "--memory-guard-gb 6" in winner.logs()


def test_without_a_limit_the_server_takes_what_it_needs(running):
    provider = running(_provider(launcher=CAPPED))

    assert "--memory-guard-gb" not in provider.logs()
    assert provider.serving_info["memory_limit"] == "none"


def test_a_limit_the_server_cannot_honour_is_ignored_with_a_warning_that_says_why(monkeypatch, running, caplog):
    import logging

    monkeypatch.setenv("MAX_MEMORY", "6GB")
    with caplog.at_level(logging.WARNING):
        provider = running(_provider(launcher=UNCAPPABLE))

    assert provider.status is ProviderStatus.READY
    assert provider.serving_info["memory_limit"] == "not configurable: the fake server has no memory flag (ignored)"
    assert any("the fake server has no memory flag" in message for message in caplog.messages)


def test_a_limit_that_cannot_be_applied_here_fails_the_provider_instead_of_running_uncapped(monkeypatch):
    monkeypatch.setenv("MAX_MEMORY", "50%")
    monkeypatch.setattr("infrastructure.providers.launcher_provider.device_memory_bytes", lambda mechanism: None)
    provider = _provider(launcher=CAPPED)

    with pytest.raises(ProviderError, match="memory"):
        provider.start()

    assert provider._process is None


def test_a_malformed_limit_fails_before_anything_is_launched(monkeypatch):
    monkeypatch.setenv("MAX_MEMORY", "lots")
    provider = _provider(launcher=CAPPED)

    with pytest.raises(ProviderError, match="MAX_MEMORY"):
        provider.start()

    assert provider._process is None


def test_a_server_that_records_nothing_still_records_a_limit_that_was_asked_for(monkeypatch, running):
    monkeypatch.setenv("MAX_MEMORY", "6GB")

    provider = running(_provider(launcher={"command": _command(), "memory_limit_unsupported": "no way"}))

    assert provider.serving_info == {"memory_limit": "not configurable: no way (ignored)"}


# -- GPU utilisation of the measured server -----------------------------------


def test_the_sample_carries_the_gpu_load_when_the_server_uses_the_gpu(running, monkeypatch):
    monkeypatch.setattr(launcher_provider, "gpu_serves_process", lambda sample, in_container: True)
    monkeypatch.setattr(launcher_provider, "gpu_utilization", lambda: {
        "gpu_utilization_percent": 42.0, "gpu_utilization_source": "test"})
    sample = running(_provider()).memory_sample()
    assert sample["gpu_utilization_percent"] == 42.0
    assert sample["gpu_utilization_source"] == "test"
    assert sample["memory_bytes"] > 0


def test_the_sample_leaves_the_gpu_load_out_when_the_server_does_not_use_the_gpu(running, monkeypatch):
    monkeypatch.setattr(launcher_provider, "gpu_serves_process", lambda sample, in_container: False)
    monkeypatch.setattr(launcher_provider, "gpu_utilization", lambda: pytest.fail("must not be probed"))
    assert "gpu_utilization_percent" not in running(_provider()).memory_sample()


def test_a_container_is_asked_whether_the_gpu_is_its_own(fake_docker, running, monkeypatch):
    asked = []
    monkeypatch.setattr(launcher_provider, "gpu_serves_process",
                        lambda sample, in_container: asked.append(in_container) or False)
    running(_provider("--label {container_name}")).memory_sample()
    assert asked == [True]


def test_a_gpu_that_cannot_be_read_leaves_the_memory_sample_intact(running, monkeypatch):
    monkeypatch.setattr(launcher_provider, "gpu_serves_process", lambda sample, in_container: True)
    monkeypatch.setattr(launcher_provider, "gpu_utilization", lambda: None)
    sample = running(_provider()).memory_sample()
    assert sample["memory_bytes"] > 0
    assert "gpu_utilization_percent" not in sample


def test_downloading_a_model_does_not_erase_the_note_about_the_memory_limit(monkeypatch, tmp_path, running):
    monkeypatch.setenv("MAX_MEMORY", "6GB")
    download = f"{shlex.quote(sys.executable)} -c \"pass\""
    provider = running(_provider(launcher={**UNCAPPABLE, "download": "command", "download_command": download,
                                           "multi_model": True}))
    note = provider.serving_info["memory_limit"]

    provider.ensure_model("org/pulled")

    assert provider.serving_info["memory_limit"] == note
    assert note.startswith("not configurable")
