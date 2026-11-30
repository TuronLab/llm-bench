import pytest

from infrastructure.serving import (
    MAX_CONCURRENT_USERS_ENV,
    MAX_CONTEXT_LENGTH_ENV,
    PREFIX_CACHE_ENV,
    freetoken_metal_kv_tokens,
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


@pytest.mark.parametrize("runtime,users,cache,expected", [
    ("llamacpp", 50, False, ["-np", "50", "-kvu", "--no-cache-prompt", "-cram", "0"]),
    ("llamacpp", 50, True, ["-np", "50", "-kvu"]),
    ("metal-llamacpp", None, False, ["--no-cache-prompt", "-cram", "0"]),
    ("vllm", 64, False, ["--max-num-seqs", "64", "--no-enable-prefix-caching"]),
    ("vllm", None, True, ["--enable-prefix-caching"]),
    ("freetoken", 50, False, ["--cache-type", "naive"]),
    ("freetoken", 50, True, []),
    ("freetoken-metal", 50, False, []),
    ("vllm_mlx", 64, False, ["--continuous-batching", "--max-num-seqs", "64",
                             "--prefill-batch-size", "64", "--completion-batch-size", "64",
                             "--disable-prefix-cache"]),
    ("vllm_mlx", None, True, ["--enable-prefix-cache"]),
    ("mlx_lm", 64, False, ["--decode-concurrency", "64", "--prompt-cache-size", "1"]),
    ("mlx_lm", None, True, []),
    ("ollama", 64, False, []),
])
def test_serving_flags(runtime, users, cache, expected):
    assert serving_flags(runtime, users, cache) == expected


def test_llamacpp_context_is_multiplied_so_each_user_keeps_its_context():
    assert llamacpp_context_size(4096, None) == 4096
    assert llamacpp_context_size(4096, 50) == 4096 * 50


@pytest.mark.parametrize("runtime,users,cache,context,expected", [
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
])
def test_serving_metadata(runtime, users, cache, context, expected):
    assert serving_metadata(runtime, users, cache, context) == expected


@pytest.mark.parametrize("runtime", ["ollama", "openai_compatible", "huggingface"])
def test_serving_metadata_is_omitted_for_unmanaged_providers(runtime):
    assert serving_metadata(runtime, 64, False) is None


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


def test_vllm_context_flag_and_runtimes_without_one():
    assert serving_flags("vllm", None, True, 65536) == ["--max-model-len", "65536", "--enable-prefix-caching"]
    # vllm-mlx and mlx-lm have no safe context flag (--max-kv-size evicts silently).
    assert serving_flags("vllm_mlx", None, True, 8192) == ["--enable-prefix-cache"]
    assert serving_flags("mlx_lm", None, True, 8192) == []


def test_freetoken_metal_kv_cache_holds_every_users_context():
    assert freetoken_metal_kv_tokens(4096, None) == 4096
    assert freetoken_metal_kv_tokens(4096, 50) == 4096 * 50
