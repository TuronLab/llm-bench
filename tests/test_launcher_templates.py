"""Built-in launcher templates and how a provider entry resolves to one."""

import pytest

from infrastructure.providers.launcher_render import plan_launch
from infrastructure.providers.launcher_templates import (
    LauncherTemplate,
    available_template_names,
    builtin_templates,
    resolve_options,
    resolve_template,
    validate_options,
)

EXPECTED = {
    "vllm", "vllm-docker", "llamacpp", "llamacpp-docker", "ollama", "ollama-docker",
    "freetoken", "freetoken-docker", "freetoken-metal", "mlx_lm", "vllm_mlx", "omlx",
    "magnitude", "openai_compatible", "huggingface",
}
SERVER_TEMPLATES = sorted(
    name for name, template in builtin_templates().items() if template.kind == "server"
)


def _plan(name, options=None, *, model="org/model", users=None, cache=False, context=None, **extra):
    template = builtin_templates()[name]
    return plan_launch(
        template, options or {}, model=model, port=40001, container_name="benchlab-test",
        models_dir="/data/models", users=users, prefix_cache=cache, context_length=context,
        model_path=extra.get("model_path", model), snapshot_dir=extra.get("snapshot_dir", "/snap"),
    )


def test_all_expected_templates_ship_with_the_repo():
    assert set(available_template_names()) == EXPECTED


@pytest.mark.parametrize("name", SERVER_TEMPLATES)
def test_every_server_template_renders_with_default_options(name):
    plan = _plan(name)
    assert plan.argv[0]
    assert "{" not in " ".join(plan.argv).replace('{"', "")


@pytest.mark.parametrize("name", [n for n in SERVER_TEMPLATES if n.endswith("-docker")])
def test_docker_templates_name_their_container_and_publish_the_port(name):
    plan = _plan(name)
    assert plan.argv[:2] == ["docker", "run"]
    assert plan.argv[plan.argv.index("--name") + 1] == "benchlab-test"
    assert any(arg.startswith("127.0.0.1:40001:") for arg in plan.argv)
    assert builtin_templates()[name].is_docker


@pytest.mark.parametrize("name", [n for n in SERVER_TEMPLATES if not n.endswith("-docker")])
def test_local_templates_do_not_use_docker(name):
    assert not builtin_templates()[name].is_docker


def test_llamacpp_command_carries_serving_settings():
    plan = _plan("llamacpp", {"gpu_layers": 40}, model="/m/model.gguf", users=4, context=2048)
    argv = plan.argv
    assert argv[0] == "llama-server"
    assert argv[argv.index("--model") + 1] == "/m/model.gguf"
    assert argv[argv.index("--n-gpu-layers") + 1] == "40"
    assert argv[argv.index("--ctx-size") + 1] == str(2048 * 4)
    assert argv[argv.index("-np") + 1] == "4"
    assert "--threads" not in argv
    assert argv[-3:] == ["--no-cache-prompt", "-cram", "0"] or "-kvu" in argv


def test_extra_args_are_appended_last():
    plan = _plan("llamacpp", {"extra_args": ["--flash-attn", "on"]})
    assert plan.argv[-2:] == ["--flash-attn", "on"]


def test_vllm_docker_mounts_a_local_model_directory():
    plan = _plan("vllm-docker", model="/weights/llama", model_path="/weights/llama")
    assert "/weights:/models:ro" in plan.argv
    assert plan.argv[plan.argv.index("--model") + 1] == "/models/llama"
    assert plan.argv[plan.argv.index("--served-model-name") + 1] == "/weights/llama"


def test_vllm_docker_requests_gpus_unless_told_otherwise():
    argv = _plan("vllm-docker").argv
    assert argv[argv.index("--gpus") + 1] == "all"
    assert "--gpus" not in _plan("vllm-docker", {"gpus": None}).argv


@pytest.mark.parametrize("name", ["llamacpp-docker", "ollama-docker"])
def test_cpu_docker_servers_ask_for_a_gpu_only_when_told(name):
    assert "--gpus" not in _plan(name).argv
    argv = _plan(name, {"gpus": "device=0"}).argv
    assert argv[argv.index("--gpus") + 1] == "device=0"


def test_vllm_passes_the_target_device_through_the_environment_only_when_set():
    assert "VLLM_TARGET_DEVICE" not in _plan("vllm").env.set
    plan = _plan("vllm-docker", {"target_device": "cpu"})
    assert plan.env.set["VLLM_TARGET_DEVICE"] == "cpu"
    assert "VLLM_TARGET_DEVICE" in plan.argv


def test_ollama_binds_a_free_port_and_the_shared_model_store():
    plan = _plan("ollama")
    assert plan.argv == ["ollama", "serve"]
    assert plan.env.set["OLLAMA_HOST"] == "127.0.0.1:40001"
    assert plan.env.set["OLLAMA_MODELS"] == "/data/models/ollama"


def test_omlx_serves_the_shared_model_directory_with_its_concurrency_flag():
    plan = _plan("omlx", users=16)
    argv = plan.argv
    assert argv[:2] == ["omlx", "serve"]
    assert argv[argv.index("--model-dir") + 1] == "/data/models/omlx"
    assert argv[argv.index("--max-concurrent-requests") + 1] == "16"
    assert argv[argv.index("--port") + 1] == "40001"


def test_freetoken_metal_serves_the_resolved_checkpoint_and_drops_inherited_keys():
    plan = _plan("freetoken-metal", snapshot_dir="/hub/snapshots/abc")
    assert plan.argv[plan.argv.index("--model") + 1] == "/hub/snapshots/abc"
    assert plan.env.unset == ["FTMETAL_API_KEY"]


def test_magnitude_has_a_fixed_port_and_its_own_api_path():
    template = builtin_templates()["magnitude"]
    assert template.port == 10100
    assert template.base_path == "/inference/v1"
    assert template.multi_model


def test_every_template_declares_what_it_needs_to_run():
    for name in SERVER_TEMPLATES:
        template = builtin_templates()[name]
        assert template.requires, f"{name} must declare the executables it needs"
        assert template.install_hint, f"{name} must say how to install them"


def test_resolve_a_builtin_template_by_name():
    template = resolve_template("llamacpp")
    assert template.name == "llamacpp"


def test_unknown_template_lists_the_available_ones():
    with pytest.raises(ValueError, match="nope.*llamacpp"):
        resolve_template("nope")


def test_a_resolved_template_is_a_copy_so_nobody_can_change_the_shipped_one():
    copy = resolve_template("llamacpp")
    copy.options["gpu_layers"] = 1
    copy.env["X"] = "y"

    assert builtin_templates()["llamacpp"].options["gpu_layers"] == 999
    assert "X" not in builtin_templates()["llamacpp"].env


def test_a_server_template_requires_a_command():
    with pytest.raises(ValueError, match="command"):
        LauncherTemplate(name="x", kind="server")


def test_command_download_requires_a_download_command():
    with pytest.raises(ValueError, match="download_command"):
        LauncherTemplate(name="x", command="x", download="command")


def test_option_typos_are_rejected_with_the_valid_names():
    template = builtin_templates()["llamacpp"]
    validate_options(template, {"gpu_layers": 1, "extra_args": []})
    with pytest.raises(ValueError, match="gpu_layer.*gpu_layers"):
        validate_options(template, {"gpu_layer": 1})


def test_a_key_is_an_option_only_where_a_launcher_declares_it():
    """A managed server is not behind a key unless its template passes one, so it is not a free option."""
    validate_options(builtin_templates()["openai_compatible"], {"api_key": "k"})
    with pytest.raises(ValueError, match="api_key"):
        validate_options(builtin_templates()["ollama"], {"api_key": "k"})


def test_docker_flags_are_not_free_form():
    """Raw `docker run` flags (--privileged, -v /:/host) would hand the host to whoever sends the YAML."""
    with pytest.raises(ValueError, match="docker_args"):
        validate_options(builtin_templates()["vllm-docker"], {"docker_args": ["--privileged"]})


DOCKER_TEMPLATES = sorted(
    name for name, template in builtin_templates().items() if template.is_docker
)


def test_the_docker_templates_are_the_ones_named_with_the_suffix():
    assert DOCKER_TEMPLATES == ["freetoken-docker", "llamacpp-docker", "ollama-docker", "vllm-docker"]


@pytest.mark.parametrize("name", DOCKER_TEMPLATES)
def test_a_docker_server_is_published_on_the_loopback_interface_only(name):
    """`-p 8000:8000` would expose an unauthenticated model server to the whole network."""
    argv = _plan(name).argv

    published = argv[argv.index("-p") + 1]
    assert published.startswith("127.0.0.1:40001:")


# --- option normalisation: the web wizard sends strings, YAML can hold anything ------------------

from infrastructure.providers.launcher_templates import normalize_options  # noqa: E402


def _normalize(options, name="vllm"):
    return normalize_options(builtin_templates()[name], options)


def test_numeric_strings_become_the_type_of_the_templates_default():
    options = _normalize({"tensor_parallel_size": "2", "gpu_memory_utilization": "0.85",
                          "max_concurrent_users": "8", "ready_timeout_seconds": "120"})

    assert options == {"tensor_parallel_size": 2, "gpu_memory_utilization": 0.85,
                       "max_concurrent_users": 8, "ready_timeout_seconds": 120.0}
    assert isinstance(options["tensor_parallel_size"], int)


def test_booleans_accept_the_usual_spellings():
    assert _normalize({"trust_remote_code": "true"}, "huggingface")["trust_remote_code"] is True
    assert _normalize({"trust_remote_code": "No"}, "huggingface")["trust_remote_code"] is False
    assert _normalize({"trust_remote_code": False}, "huggingface")["trust_remote_code"] is False


def test_an_empty_string_means_the_option_was_left_blank():
    """A blank field of the wizard must fall back to the template's default, not override it."""
    assert _normalize({"gpu_memory_utilization": "", "threads": "  "}) == {}


def test_none_is_kept_because_it_explicitly_drops_a_flag():
    assert _normalize({"gpu_memory_utilization": None}) == {"gpu_memory_utilization": None}


@pytest.mark.parametrize("options", [
    {"tensor_parallel_size": "two"},
    {"gpu_memory_utilization": "lots"},
    {"vision_capable": "maybe"},
    {"max_concurrent_users": 0},
    {"max_concurrent_users": "-3"},
    {"context_length": True},
    {"extra_args": 5},
    {"extra_args": [["nested"]]},
    {"extra_args": [{"a": 1}]},
])
def test_an_option_of_the_wrong_kind_is_rejected_with_its_name(options):
    with pytest.raises(ValueError, match=next(iter(options))):
        _normalize(options)


def test_lists_hold_only_strings_and_a_string_is_split_like_a_shell_would():
    assert _normalize({"extra_args": ["--seed", 7, 1.5]})["extra_args"] == ["--seed", "7", "1.5"]
    assert _normalize({"extra_args": "--seed 7 --name 'a b'"})["extra_args"] == ["--seed", "7", "--name", "a b"]


def test_an_unterminated_quote_in_a_list_string_is_rejected():
    with pytest.raises(ValueError, match="extra_args"):
        _normalize({"extra_args": "--name 'a b"})


def test_options_the_template_does_not_type_pass_through_untouched():
    assert _normalize({"image": "vllm/vllm-openai:v0.9", "api_key": "k"}, "vllm-docker") == {
        "image": "vllm/vllm-openai:v0.9", "api_key": "k"}


# --- references to the environment ---------------------------------------------------------------


def test_a_reference_is_not_converted_before_it_is_resolved():
    """`${TP}` cannot be turned into a number until the variable is read."""
    assert _normalize({"tensor_parallel_size": "${TP}"}) == {"tensor_parallel_size": "${TP}"}


def test_resolving_expands_the_references_and_then_converts(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_TP", "2")
    monkeypatch.setenv("BENCHLAB_TEST_KEY", "sk-1")

    options = resolve_options(builtin_templates()["vllm"], {
        "tensor_parallel_size": "${BENCHLAB_TEST_TP}", "api_key": "${BENCHLAB_TEST_KEY}", "dtype": "auto",
    })

    assert options == {"tensor_parallel_size": 2, "api_key": "sk-1", "dtype": "auto"}


def test_resolving_an_unset_variable_fails_and_names_it(monkeypatch):
    monkeypatch.delenv("BENCHLAB_TEST_NOPE", raising=False)
    with pytest.raises(ValueError, match="BENCHLAB_TEST_NOPE"):
        resolve_options(builtin_templates()["vllm"], {"api_key": "${BENCHLAB_TEST_NOPE}"})


# --- one value per option: nothing may smuggle extra arguments into a command ----------------------


@pytest.mark.parametrize("name, options", [
    ("ollama-docker", {"image": ["--privileged", "-v", "/:/host", "alpine", "chroot", "/host"]}),
    ("vllm-docker", {"gpus": ["all", "--privileged"]}),
    ("vllm", {"dtype": ["half", "--trust-remote-code"]}),
    ("vllm", {"dtype": {"a": 1}}),
])
def test_an_option_that_takes_one_value_cannot_carry_a_list_or_a_mapping(name, options):
    """A list expands into several arguments, so `image: [--privileged, ...]` would add docker flags."""
    with pytest.raises(ValueError, match=next(iter(options))):
        _normalize(options, name)


@pytest.mark.parametrize("key, value", [
    ("image", "--privileged"), ("image", "-v"), ("image", "a b"), ("image", "a;b"), ("image", "a\nb"),
    ("gpus", "--privileged"), ("gpus", "all --pid=host"), ("gpus", True), ("gpus", "device=0 -v"),
    ("shm_size", "-1g"), ("shm_size", "big"), ("shm_size", "1g --privileged"),
])
def test_docker_values_that_would_become_flags_are_refused(key, value):
    with pytest.raises(ValueError, match=key):
        _normalize({key: value}, "vllm-docker")


@pytest.mark.parametrize("key, value", [
    ("gpus", "all"), ("gpus", 2), ("gpus", "device=0"), ("gpus", '"device=0,1"'),
    ("shm_size", "16g"), ("shm_size", "512m"), ("shm_size", "1gb"),
])
def test_ordinary_docker_values_are_accepted(key, value):
    assert _normalize({key: value}, "vllm-docker") == {key: value}


@pytest.mark.parametrize("name, image", [
    ("vllm-docker", "vllm/vllm-openai:v0.9.1"),
    ("vllm-docker", "vllm/vllm-openai@sha256:abc123"),
    ("vllm-docker", "vllm/vllm-openai"),
    ("llamacpp-docker", "ghcr.io/ggml-org/llama.cpp:server-cuda"),
    ("ollama-docker", "ollama/ollama:0.5.1"),
])
def test_an_image_can_be_another_version_of_the_one_the_launcher_ships(name, image):
    assert _normalize({"image": image}, name) == {"image": image}


@pytest.mark.parametrize("name, image", [
    ("vllm-docker", "attacker/img:latest"),
    ("vllm-docker", "vllm/vllm-openai-evil:1"),
    ("vllm-docker", "docker.io/vllm/vllm-openai:1"),
    ("vllm-docker", "evil.example:5000/vllm/vllm-openai:1"),
    ("ollama-docker", "ghcr.io/ggml-org/llama.cpp:server"),
])
def test_an_image_from_another_repository_is_refused(name, image):
    """The image is the code that runs, with the models folder mounted: only its version is the experiment's to choose."""
    with pytest.raises(ValueError, match="image.*repository"):
        _normalize({"image": image}, name)


def test_every_docker_argument_before_the_image_is_fixed_or_checked():
    """A new option dropped into the flags of `docker run` must be given a pattern first."""
    import re
    import shlex

    from infrastructure.providers.launcher_render import REQUIRED_PLACEHOLDERS
    from infrastructure.providers.launcher_templates import DOCKER_OPTION_PATTERNS

    internal = REQUIRED_PLACEHOLDERS | {"model_mount", "memory_flags"}
    for name in DOCKER_TEMPLATES:
        tokens = shlex.split(builtin_templates()[name].command)
        before_image = tokens[: tokens.index("{image}")]
        placeholders = set(re.findall(r"\{(\w+)\}", " ".join(before_image)))
        assert placeholders <= internal | set(DOCKER_OPTION_PATTERNS), (name, placeholders)


def test_the_docker_checks_apply_once_a_reference_is_resolved(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_IMAGE", "--privileged")

    with pytest.raises(ValueError, match="image"):
        resolve_options(builtin_templates()["vllm-docker"], {"image": "${BENCHLAB_TEST_IMAGE}"})


# --- a value read from the environment is never quoted back in an error ---------------------------


def test_an_invalid_value_read_from_the_environment_is_not_quoted(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_SECRET", "sk-live-abc")

    with pytest.raises(ValueError) as error:
        resolve_options(builtin_templates()["openai_compatible"],
                        {"ready_timeout_seconds": "${BENCHLAB_TEST_SECRET}"})

    assert "ready_timeout_seconds" in str(error.value)
    assert "sk-live-abc" not in str(error.value)


def test_a_value_that_cannot_be_split_into_arguments_is_not_quoted_either(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_SECRET", "it's-secret")

    with pytest.raises(ValueError) as error:
        resolve_options(builtin_templates()["vllm"], {"extra_args": "--key ${BENCHLAB_TEST_SECRET}"})

    assert "extra_args" in str(error.value)
    assert "secret" not in str(error.value)


def test_a_value_that_was_written_out_is_still_quoted_to_help_the_author():
    with pytest.raises(ValueError, match="'two'"):
        resolve_options(builtin_templates()["vllm"], {"tensor_parallel_size": "two"})


# -- memory limit ------------------------------------------------------------------------------


@pytest.mark.parametrize("name", SERVER_TEMPLATES)
def test_every_server_template_says_how_its_memory_is_capped_or_why_it_cannot_be(name):
    template = builtin_templates()[name]

    assert (template.memory_limit is None) != (template.memory_limit_unsupported is None), (
        f"{name} must declare exactly one of memory_limit and memory_limit_unsupported"
    )


def test_the_templates_that_can_cap_memory_are_the_ones_whose_server_has_a_way():
    capped = {name for name, template in builtin_templates().items() if template.memory_limit}

    assert capped == {"vllm", "vllm-docker", "vllm_mlx", "omlx", "llamacpp-docker", "ollama-docker"}


@pytest.mark.parametrize("fields, message", [
    ({"memory_limit": "docker", "command": "serve {model}"}, "memory_flags"),
    ({"memory_limit": "vllm", "command": "serve {model}"}, "gpu_memory_utilization"),
    ({"memory_limit": "docker", "memory_limit_unsupported": "no", "command": "serve {memory_flags}"}, "either"),
    ({"memory_limit": "magic", "command": "serve"}, "magic"),
])
def test_a_template_that_declares_its_memory_mechanism_must_use_it(fields, message):
    with pytest.raises(ValueError, match=message):
        LauncherTemplate(name="x", **fields)


def test_the_reason_a_memory_limit_is_ignored_comes_from_the_template():
    from infrastructure.providers.launcher_templates import memory_support

    assert memory_support(builtin_templates()["vllm"]) == ("vllm", None)
    mechanism, reason = memory_support(builtin_templates()["llamacpp"])
    assert mechanism is None and "llama-server" in reason
    assert "remote" in memory_support(builtin_templates()["openai_compatible"])[1]
    assert "harness" in memory_support(builtin_templates()["huggingface"])[1]


@pytest.mark.parametrize("value, expected", [("16", "16GB"), (16, "16GB"), ("50%", "50%"), (" 8 gb ", "8GB")])
def test_the_memory_limit_option_is_normalised_to_the_text_that_reads_back(value, expected):
    from infrastructure.providers.launcher_templates import normalize_options

    assert normalize_options(builtin_templates()["omlx"], {"memory_limit": value}) == {"memory_limit": expected}


def test_a_blank_memory_limit_means_no_cap_and_a_reference_waits_to_be_resolved():
    from infrastructure.providers.launcher_templates import normalize_options

    omlx = builtin_templates()["omlx"]
    assert normalize_options(omlx, {"memory_limit": ""}) == {}
    assert normalize_options(omlx, {"memory_limit": "${CAP}"}) == {"memory_limit": "${CAP}"}


@pytest.mark.parametrize("value", ["lots", "0", "150%", -1])
def test_a_memory_limit_that_means_nothing_is_rejected_with_its_option_name(value):
    from infrastructure.providers.launcher_templates import normalize_options

    with pytest.raises(ValueError, match="memory_limit"):
        normalize_options(builtin_templates()["omlx"], {"memory_limit": value})


@pytest.mark.parametrize("name", ["vllm", "vllm-docker"])
def test_vllm_takes_either_the_common_limit_or_its_own_fraction_never_both(name):
    template = builtin_templates()[name]

    validate_options(template, {"memory_limit": "8GB"})
    validate_options(template, {"gpu_memory_utilization": 0.5})
    with pytest.raises(ValueError, match="memory_limit.*gpu_memory_utilization"):
        validate_options(template, {"memory_limit": "8GB", "gpu_memory_utilization": 0.5})


@pytest.mark.parametrize("name, flag", [
    ("llamacpp-docker", "--memory"), ("ollama-docker", "--memory"), ("omlx", "--memory-guard-gb"),
    ("vllm_mlx", "--gpu-memory-utilization"),
])
def test_the_flags_that_cap_memory_reach_the_command(name, flag):
    from infrastructure.memory_limit import GIB, MemoryLimit, plan_memory_limit
    from infrastructure.providers.launcher_templates import memory_support

    template = builtin_templates()[name]
    plan = plan_memory_limit(memory_support(template)[0], MemoryLimit(gigabytes=4), 16 * GIB)
    argv = plan_launch(
        template, {}, model="org/model", port=40001, container_name="benchlab-test", models_dir="/data/models",
        users=None, prefix_cache=False, context_length=None, model_path="org/model", snapshot_dir="/snap",
        memory=plan,
    ).argv

    assert flag in argv
    if template.is_docker:  # docker flags only count before the image
        assert argv.index(flag) < argv.index(template.options["image"])


def test_the_vllm_fraction_replaces_the_option_in_the_command():
    from infrastructure.memory_limit import MemoryLimit, plan_memory_limit

    plan = plan_memory_limit("vllm", MemoryLimit(percent=40), None)
    argv = plan_launch(
        builtin_templates()["vllm"], {}, model="org/model", port=40001, container_name=None,
        models_dir="/data/models", users=None, prefix_cache=False, context_length=None,
        model_path="org/model", snapshot_dir="/snap", memory=plan,
    ).argv

    assert argv[argv.index("--gpu-memory-utilization") + 1] == "0.4"


# -- a reference that survives the expansion is text, and is checked like any other --------------


def test_a_reference_left_in_a_resolved_value_is_validated_like_any_other():
    from infrastructure.providers.launcher_templates import resolve_options

    # The default stops at the first `}`, so a `${...}` is left behind as plain text.
    options = {"image": "${BENCHLAB_NOPE:---volume=/:/h${BENCHLAB_B}}"}
    with pytest.raises(ValueError, match="image"):
        resolve_options(builtin_templates()["llamacpp-docker"], options, environ={})


def test_a_list_option_that_resolves_to_text_with_a_leftover_reference_becomes_a_list():
    from infrastructure.providers.launcher_templates import resolve_options

    options = {"extra_args": "${BENCHLAB_NOPE:---enable-prefix-caching ${BENCHLAB_B}}"}
    resolved = resolve_options(builtin_templates()["vllm"], options, environ={})
    assert resolved["extra_args"] == ["--enable-prefix-caching", "${BENCHLAB_B}"]
