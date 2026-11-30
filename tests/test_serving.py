import pytest

from infrastructure.serving import (
    MAX_CONCURRENT_USERS_ENV,
    PREFIX_CACHE_ENV,
    llamacpp_context_size,
    max_concurrent_users_from_env,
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


@pytest.mark.parametrize("runtime,users,cache,expected", [
    ("vllm", 64, False, {"max_concurrent_users": 64, "prefix_cache": "disabled"}),
    ("vllm", None, True, {"max_concurrent_users": "provider default", "prefix_cache": "enabled"}),
    ("mlx_lm", 64, False, {"max_concurrent_users": 64,
                           "prefix_cache": "minimized (1 entry; cannot be fully disabled)"}),
    ("freetoken-metal", 50, False, {"max_concurrent_users": 50,
                                    "prefix_cache": "not configurable (no flag documented)"}),
    ("freetoken-metal", 50, True, {"max_concurrent_users": 50, "prefix_cache": "enabled"}),
])
def test_serving_metadata(runtime, users, cache, expected):
    assert serving_metadata(runtime, users, cache) == expected


@pytest.mark.parametrize("runtime", ["ollama", "openai_compatible", "huggingface"])
def test_serving_metadata_is_omitted_for_unmanaged_providers(runtime):
    assert serving_metadata(runtime, 64, False) is None
