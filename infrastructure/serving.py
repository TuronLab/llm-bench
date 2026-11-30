"""Server flags that make load tests measure real concurrency.

Two environment variables control every provider the same way:

``MAX_CONCURRENT_USERS``
    Number of requests each server must decode at once. Unset leaves every
    runtime on its own default, which queues users on most of them (for
    example ``ftm`` serves one request at a time). Set it to at least the
    highest ``load_testing.concurrent_users`` value.

``ENABLE_PREFIX_CACHE``
    Load tests send the same prompt to every user, so a prefix cache would let
    nearly all requests skip prefill. It is **disabled by default**; set it to
    ``true`` only to measure the cache itself.

This module only uses the standard library because the native macOS agent
imports it too.
"""

from __future__ import annotations

import os

MAX_CONCURRENT_USERS_ENV = "MAX_CONCURRENT_USERS"
PREFIX_CACHE_ENV = "ENABLE_PREFIX_CACHE"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def positive_int(value: object, name: str) -> int:
    """Return ``value`` as an int >= 1, rejecting bools, floats and text."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def max_concurrent_users_from_env() -> int | None:
    """Read ``MAX_CONCURRENT_USERS``; ``None`` when unset or blank."""
    raw = os.environ.get(MAX_CONCURRENT_USERS_ENV, "").strip()
    if not raw:
        return None
    try:
        return positive_int(int(raw), MAX_CONCURRENT_USERS_ENV)
    except ValueError:
        raise ValueError(f"{MAX_CONCURRENT_USERS_ENV} must be a positive integer, got {raw!r}") from None


def prefix_cache_from_env() -> bool:
    """Read ``ENABLE_PREFIX_CACHE``; disabled when unset or blank."""
    raw = os.environ.get(PREFIX_CACHE_ENV, "").strip().lower()
    if not raw or raw in _FALSE:
        return False
    if raw in _TRUE:
        return True
    raise ValueError(f"{PREFIX_CACHE_ENV} must be true or false, got {raw!r}")


def serving_flags(runtime: str, users: int | None, prefix_cache: bool) -> list[str]:
    """CLI flags for ``runtime`` implementing the two settings above.

    ``freetoken`` and ``freetoken-metal`` size their concurrency through
    ``--max-running-requests``, which their providers already pass, so only the
    cache flag is returned for them. ``freetoken-metal`` documents no cache
    flag, and ``ollama`` is not managed by these settings.
    """
    flags: list[str] = []
    n = str(users) if users else None
    if runtime in ("llamacpp", "metal-llamacpp"):
        if n:
            flags += ["-np", n, "-kvu"]
        if not prefix_cache:
            flags += ["--no-cache-prompt", "-cram", "0"]
    elif runtime == "vllm":
        if n:
            flags += ["--max-num-seqs", n]
        flags.append("--enable-prefix-caching" if prefix_cache else "--no-enable-prefix-caching")
    elif runtime == "freetoken":
        if not prefix_cache:
            flags += ["--cache-type", "naive"]
    elif runtime == "vllm_mlx":
        if n:
            flags += ["--continuous-batching", "--max-num-seqs", n,
                      "--prefill-batch-size", n, "--completion-batch-size", n]
        flags.append("--enable-prefix-cache" if prefix_cache else "--disable-prefix-cache")
    elif runtime == "mlx_lm":
        if n:
            flags += ["--decode-concurrency", n]
        if not prefix_cache:
            # mlx-lm cannot turn its prompt cache off; one entry is the minimum,
            # so prefill may still come out slightly optimistic.
            flags += ["--prompt-cache-size", "1"]
    return flags


# Runtimes configured by the two settings; any other provider is left alone.
MANAGED_RUNTIMES = ("llamacpp", "metal-llamacpp", "vllm", "freetoken", "freetoken-metal",
                    "vllm_mlx", "mlx_lm")


def serving_metadata(runtime: str, users: int | None, prefix_cache: bool) -> dict[str, object] | None:
    """Effective settings to record with a result, or ``None`` if not managed.

    Shown in the load-testing table so every row states how many users the
    server could decode at once and whether prefill was cached.
    """
    if runtime not in MANAGED_RUNTIMES:
        return None
    if runtime == "freetoken-metal" and not prefix_cache:
        cache = "not configurable (no flag documented)"
    elif prefix_cache:
        cache = "enabled"
    elif runtime == "mlx_lm":
        cache = "minimized (1 entry; cannot be fully disabled)"
    else:
        cache = "disabled"
    return {"max_concurrent_users": users or "provider default", "prefix_cache": cache}


def llamacpp_context_size(context_length: int, users: int | None) -> int:
    """``--ctx-size`` so each of ``users`` slots keeps ``context_length`` tokens.

    llama.cpp splits ``--ctx-size`` between its ``-np`` slots (and with ``-kvu``
    they share one pool of that size), so it must grow with the user count.
    """
    return context_length * users if users else context_length
