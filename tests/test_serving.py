import pytest

from infrastructure.providers.launcher_templates import builtin_templates
from infrastructure.serving import (
    MAX_CONCURRENT_USERS_ENV,
    MAX_CONTEXT_LENGTH_ENV,
    MANAGED_FAMILIES,
    PREFIX_CACHE_ENV,
    environment_problems,
    forbidden_load_test_flags,
    freetoken_metal_kv_tokens,
    literal_extra_args,
    llamacpp_context_size,
    max_concurrent_users_from_env,
    max_context_length_from_env,
    prefix_cache_from_env,
    serving_flags,
    serving_metadata,
)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_max_concurrent_users_is_unset_by_default(monkeypatch, value):
    monkeypatch.delenv(MAX_CONCURRENT_USERS_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(MAX_CONCURRENT_USERS_ENV, value)
    assert max_concurrent_users_from_env() is None


def test_max_concurrent_users_is_parsed(monkeypatch):
    monkeypatch.setenv(MAX_CONCURRENT_USERS_ENV, " 50 ")
    assert max_concurrent_users_from_env() == 50


@pytest.mark.parametrize("value", ["0", "-3", "abc", "1.5"])
def test_max_concurrent_users_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv(MAX_CONCURRENT_USERS_ENV, value)
    with pytest.raises(ValueError, match=MAX_CONCURRENT_USERS_ENV):
        max_concurrent_users_from_env()


def test_prefix_cache_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv(PREFIX_CACHE_ENV, raising=False)
    assert prefix_cache_from_env() is False
    monkeypatch.setenv(PREFIX_CACHE_ENV, "")
    assert prefix_cache_from_env() is False


@pytest.mark.parametrize("value,expected", [
    ("true", True), ("1", True), ("YES", True), ("on", True),
    ("false", False), ("0", False), ("No", False), ("off", False),
])
def test_prefix_cache_parses_booleans(monkeypatch, value, expected):
    monkeypatch.setenv(PREFIX_CACHE_ENV, value)
    assert prefix_cache_from_env() is expected


def test_prefix_cache_rejects_invalid_values(monkeypatch):
    monkeypatch.setenv(PREFIX_CACHE_ENV, "maybe")
    with pytest.raises(ValueError, match=PREFIX_CACHE_ENV):
        prefix_cache_from_env()


@pytest.mark.parametrize("family,users,cache,context,expected", [
    ("llamacpp", 50, False, None, ["-np", "50", "-kvu", "--no-cache-prompt", "-cram", "0"]),
    ("llamacpp", 50, True, None, ["-np", "50", "-kvu"]),
    ("llamacpp", None, False, None, ["--no-cache-prompt", "-cram", "0"]),
    # --ctx-size is split between the slots, so it grows with the user count.
    ("llamacpp", 50, True, 2048, ["--ctx-size", str(2048 * 50), "-np", "50", "-kvu"]),
    ("llamacpp", None, False, 4096, ["--ctx-size", "4096", "--no-cache-prompt", "-cram", "0"]),
    ("vllm", 64, False, None, ["--max-num-seqs", "64", "--no-enable-prefix-caching"]),
    ("vllm", None, True, None, ["--enable-prefix-caching"]),
    ("vllm", None, True, 65536, ["--max-model-len", "65536", "--enable-prefix-caching"]),
    ("freetoken", 50, False, None, ["--max-running-requests", "50", "--cache-type", "naive"]),
    ("freetoken", 50, True, 32768, ["--max-running-requests", "50", "--max-seq-len-override", "32768"]),
    ("freetoken", None, False, None, ["--cache-type", "naive"]),
    ("freetoken-metal", 50, False, None, ["--max-running-requests", "50"]),
    ("freetoken-metal", 50, True, 4096, ["--max-running-requests", "50", "--num-token", str(4096 * 50)]),
    ("freetoken-metal", None, False, 4096, ["--num-token", "4096"]),
    ("vllm_mlx", 64, False, None, ["--continuous-batching", "--max-num-seqs", "64",
                                   "--prefill-batch-size", "64", "--completion-batch-size", "64",
                                   "--disable-prefix-cache"]),
    ("vllm_mlx", None, True, None, ["--enable-prefix-cache"]),
    ("mlx_lm", 64, False, None, ["--decode-concurrency", "64", "--prompt-cache-size", "1"]),
    ("mlx_lm", None, True, None, []),
    ("omlx", 16, False, None, ["--max-concurrent-requests", "16", "--no-cache"]),
    ("omlx", None, False, None, ["--no-cache"]),
    ("omlx", None, True, 8192, []),
    ("magnitude", 16, False, 8192, []),
    ("ollama", 64, False, None, []),
    ("unknown-custom-server", 64, False, 4096, []),
])
def test_serving_flags(family, users, cache, context, expected):
    assert serving_flags(family, users, cache, context) == expected


def test_llamacpp_context_is_multiplied_so_each_user_keeps_its_context():
    assert llamacpp_context_size(4096, None) == 4096
    assert llamacpp_context_size(4096, 50) == 4096 * 50


@pytest.mark.parametrize("family,users,cache,context,expected", [
    ("vllm", 64, False, 65536, {"max_concurrent_users": 64, "max_context_length": 65536,
                                "prefix_cache": "disabled"}),
    ("vllm", None, True, None, {"max_concurrent_users": "provider default",
                                "max_context_length": "provider default", "prefix_cache": "enabled"}),
    ("mlx_lm", 64, False, 8192, {"max_concurrent_users": 64,
                                 "max_context_length": "not configurable (no context flag)",
                                 "prefix_cache": "minimized (1 entry; cannot be fully disabled)"}),
    ("vllm_mlx", 64, False, None, {"max_concurrent_users": 64,
                                   "max_context_length": "not configurable (no context flag)",
                                   "prefix_cache": "disabled"}),
    ("freetoken-metal", 50, False, 4096, {"max_concurrent_users": 50, "max_context_length": 4096,
                                          "prefix_cache": "not configurable (no flag documented)"}),
    ("freetoken-metal", 50, True, None, {"max_concurrent_users": 50,
                                         "max_context_length": "provider default",
                                         "prefix_cache": "enabled"}),
    ("omlx", 16, False, 8192, {"max_concurrent_users": 16,
                               "max_context_length": "not configurable (no context flag)",
                               "prefix_cache": "disabled"}),
    ("omlx", None, True, None, {"max_concurrent_users": "provider default",
                                "max_context_length": "not configurable (no context flag)",
                                "prefix_cache": "enabled"}),
    ("magnitude", 16, False, 8192, {"max_concurrent_users": "not configurable (no flag documented)",
                                    "max_context_length": "not configurable (no context flag)",
                                    "prefix_cache": "not configurable (no flag documented)"}),
])
def test_serving_metadata(family, users, cache, context, expected):
    assert serving_metadata(family, users, cache, context) == expected


@pytest.mark.parametrize("family", MANAGED_FAMILIES)
def test_by_default_no_runtime_is_recorded_with_its_prefix_cache_on(monkeypatch, family):
    """Every user sends the same prompt, so a cached prefix would make a load test unrealistic.

    With the default settings each runtime either has its cache turned off or the
    result says plainly that it could not be.
    """
    monkeypatch.delenv(PREFIX_CACHE_ENV, raising=False)

    cache = serving_metadata(family, None, prefix_cache_from_env())["prefix_cache"]

    assert cache != "enabled"
    assert cache.startswith(("disabled", "minimized", "not configurable"))


@pytest.mark.parametrize("family", ["openai_compatible", "huggingface", None, "custom"])
def test_serving_metadata_is_omitted_for_unmanaged_providers(family):
    assert serving_metadata(family, 64, False) is None


@pytest.mark.parametrize("value", [None, "", " "])
def test_max_context_length_is_unset_by_default(monkeypatch, value):
    monkeypatch.delenv(MAX_CONTEXT_LENGTH_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(MAX_CONTEXT_LENGTH_ENV, value)
    assert max_context_length_from_env() is None


def test_max_context_length_is_parsed(monkeypatch):
    monkeypatch.setenv(MAX_CONTEXT_LENGTH_ENV, "65536")
    assert max_context_length_from_env() == 65536


@pytest.mark.parametrize("value", ["0", "-1", "64k", "1.5"])
def test_max_context_length_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv(MAX_CONTEXT_LENGTH_ENV, value)
    with pytest.raises(ValueError, match=MAX_CONTEXT_LENGTH_ENV):
        max_context_length_from_env()


def test_runtimes_without_a_safe_context_flag_ignore_the_context():
    # vllm-mlx and mlx-lm have no safe context flag (--max-kv-size evicts silently).
    assert serving_flags("vllm_mlx", None, True, 8192) == ["--enable-prefix-cache"]
    assert serving_flags("mlx_lm", None, True, 8192) == []


def test_freetoken_metal_kv_cache_holds_every_users_context():
    assert freetoken_metal_kv_tokens(4096, None) == 4096
    assert freetoken_metal_kv_tokens(4096, 50) == 4096 * 50


# -- audit: nothing that serves a load test may cache its prompts ------------------------------

# For each family with a switch, the flags that turn its cache off.
CACHE_OFF_FLAGS = {
    "llamacpp": ["--no-cache-prompt", "-cram", "0"],
    "vllm": ["--no-enable-prefix-caching"],
    "freetoken": ["--cache-type", "naive"],
    "vllm_mlx": ["--disable-prefix-cache"],
    "mlx_lm": ["--prompt-cache-size", "1"],
    "omlx": ["--no-cache"],
}
# Families whose server has no switch: the result must say so.
NO_SWITCH_FAMILIES = ("freetoken-metal", "magnitude", "ollama", "remote")
SERVER_TEMPLATES = {name: template for name, template in builtin_templates().items() if template.kind == "server"}


@pytest.mark.parametrize("name", sorted(SERVER_TEMPLATES))
def test_every_server_template_declares_how_its_prefix_cache_is_handled(name):
    family = SERVER_TEMPLATES[name].serving

    assert family in CACHE_OFF_FLAGS or family in NO_SWITCH_FAMILIES, (
        f"{name} must declare a `serving` family whose prefix cache is turned off, or one that records "
        "that it cannot be"
    )


@pytest.mark.parametrize("name", sorted(SERVER_TEMPLATES))
def test_the_command_of_a_template_with_a_cache_switch_carries_the_flags_that_turn_it_off(name):
    template = SERVER_TEMPLATES[name]
    if template.serving not in CACHE_OFF_FLAGS:
        pytest.skip("no switch to carry")

    assert "{serving_flags}" in template.command
    assert all(flag in serving_flags(template.serving, 4, False, 4096) for flag in CACHE_OFF_FLAGS[template.serving])


@pytest.mark.parametrize("family", NO_SWITCH_FAMILIES)
def test_a_server_whose_cache_cannot_be_switched_says_so_in_its_results(family):
    assert serving_metadata(family, None, False)["prefix_cache"].startswith("not configurable")


def test_a_remote_endpoint_and_ollama_get_no_flags():
    assert serving_flags("remote", 4, False, 4096) == []
    assert serving_flags("ollama", 4, False, 4096) == []


@pytest.mark.parametrize("family", ["ollama", "magnitude", "remote"])
def test_a_server_that_is_given_no_flags_never_records_users_or_context_it_was_not_given(family):
    recorded = serving_metadata(family, 8, False, 65536)

    assert serving_flags(family, 8, False, 65536) == []
    assert recorded["max_concurrent_users"].startswith("not configurable")
    assert recorded["max_context_length"].startswith("not configurable")


# -- environment settings that cannot be used with load tests -----------------------------------


def _clean_env(monkeypatch):
    for name in (MAX_CONCURRENT_USERS_ENV, MAX_CONTEXT_LENGTH_ENV, PREFIX_CACHE_ENV, "MAX_MEMORY"):
        monkeypatch.delenv(name, raising=False)


def test_a_clean_environment_has_no_problems(monkeypatch):
    _clean_env(monkeypatch)

    assert environment_problems(load_testing=True) == []


def test_the_prefix_cache_cannot_be_enabled_for_an_experiment_with_load_testing(monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv(PREFIX_CACHE_ENV, "true")

    problems = environment_problems(load_testing=True)

    assert len(problems) == 1 and PREFIX_CACHE_ENV in problems[0] and "load testing" in problems[0]
    assert environment_problems(load_testing=False) == []


@pytest.mark.parametrize("name, value", [
    (MAX_CONCURRENT_USERS_ENV, "many"), (MAX_CONTEXT_LENGTH_ENV, "0"), (PREFIX_CACHE_ENV, "maybe"),
    ("MAX_MEMORY", "lots"),
])
def test_a_malformed_setting_is_reported_with_its_name(monkeypatch, name, value):
    _clean_env(monkeypatch)
    monkeypatch.setenv(name, value)

    problems = environment_problems(load_testing=False)

    assert len(problems) == 1 and name in problems[0]


# -- flags an experiment may not pass to a server it load-tests ---------------------------------


@pytest.mark.parametrize("args, flag", [
    (["--enable-prefix-caching"], "--enable-prefix-caching"),
    (["--cache-reuse", "256"], "--cache-reuse"),
    (["--cache-type=radix"], "--cache-type"),
    (["-cram", "4096"], "-cram"),
    (["--speculative-model", "small"], "--speculative-model"),
    (["--draft-max=8"], "--draft-max"),
    (["--max-num-seqs", "512"], "--max-num-seqs"),
    (["--ctx-size", "999999"], "--ctx-size"),
    (["--gpu-memory-utilization", "0.5"], "--gpu-memory-utilization"),
    (["--memory-guard-gb", "4"], "--memory-guard-gb"),
])
def test_flags_that_would_compromise_a_load_test_are_refused_with_the_reason(args, flag):
    problems = forbidden_load_test_flags(["--served-model-name", "x", *args])

    assert len(problems) == 1
    assert problems[0].startswith(flag)


def test_ordinary_server_flags_are_left_alone():
    assert forbidden_load_test_flags(["--dtype", "bfloat16", "--trust-remote-code", "--enforce-eager"]) == []
    assert forbidden_load_test_flags([]) == []


# -- reviewer findings: other spellings of the same flag -------------------------------------


@pytest.mark.parametrize("arg", ["--enable_prefix_caching", "--max_model_len=4096", "--gpu_memory_utilization",
                                 "--Enable-Prefix-Caching".lower(), "--max-model-len=4096", "-np=4"])
def test_the_same_flag_spelled_with_underscores_is_refused_too(arg):
    # argparse-based servers (vLLM, mlx-lm, vllm-mlx) accept `_` where the documented flag has `-`.
    assert forbidden_load_test_flags([arg])


def test_a_short_flag_with_an_underscore_is_left_alone():
    assert forbidden_load_test_flags(["-c_4096"]) == []


def test_only_the_references_are_dropped_from_a_string_of_extra_args():
    assert literal_extra_args("--enable-prefix-caching ${X} --threads 4") == [
        "--enable-prefix-caching", "--threads", "4"]
    assert literal_extra_args("--api-key=${K}") == []
