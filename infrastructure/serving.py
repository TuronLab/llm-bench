"""Server flags that make load tests measure real concurrency.

Four environment variables control every provider the same way:

``MAX_CONCURRENT_USERS``
    Number of requests each server must decode at once. Unset leaves every
    runtime on its own default, which queues users on most of them (for
    example ``ftm`` serves one request at a time). Set it to at least the
    highest ``load_testing.concurrent_users`` value.

``ENABLE_PREFIX_CACHE``
    Load tests send the same prompt to every user, so a prefix cache would let
    nearly all requests skip prefill. It is **disabled by default**, and an
    experiment with load testing refuses ``true`` (see ``environment_problems``).
    It only exists for experiments without load testing.

``MAX_CONTEXT_LENGTH``
    Tokens (prompt plus output) each user can use. Servers that size their KV
    cache from free memory would otherwise queue users in batches whenever they
    do not all fit, so pinning it makes that limit explicit and comparable.
    Unset leaves every runtime on its own default.

``MAX_MEMORY``
    A memory cap in GB or as a percentage, to compare runtimes on a smaller
    machine. See ``infrastructure/memory_limit.py``.

This module only uses the standard library.
"""

from __future__ import annotations

import os
import shlex
from typing import Sequence

from infrastructure.memory_limit import memory_limit_from_env

MAX_CONCURRENT_USERS_ENV = "MAX_CONCURRENT_USERS"
PREFIX_CACHE_ENV = "ENABLE_PREFIX_CACHE"
MAX_CONTEXT_LENGTH_ENV = "MAX_CONTEXT_LENGTH"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def positive_int(value: object, name: str) -> int:
    """Return ``value`` as an int >= 1, rejecting bools, floats and text."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _positive_int_from_env(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return positive_int(int(raw), name)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}") from None


def max_concurrent_users_from_env() -> int | None:
    """Read ``MAX_CONCURRENT_USERS``; ``None`` when unset or blank."""
    return _positive_int_from_env(MAX_CONCURRENT_USERS_ENV)


def max_context_length_from_env() -> int | None:
    """Read ``MAX_CONTEXT_LENGTH``; ``None`` when unset or blank."""
    return _positive_int_from_env(MAX_CONTEXT_LENGTH_ENV)


def prefix_cache_from_env() -> bool:
    """Read ``ENABLE_PREFIX_CACHE``; disabled when unset or blank."""
    raw = os.environ.get(PREFIX_CACHE_ENV, "").strip().lower()
    if not raw or raw in _FALSE:
        return False
    if raw in _TRUE:
        return True
    raise ValueError(f"{PREFIX_CACHE_ENV} must be true or false, got {raw!r}")


def serving_flags(family: str | None, users: int | None, prefix_cache: bool,
                  context_length: int | None = None) -> list[str]:
    """CLI flags for the server ``family`` implementing the three settings above.

    ``family`` is the ``serving`` field of a launcher template: the name of the
    flag dialect its server speaks. Families that have no flag for a setting
    simply leave it out (see ``serving_metadata`` for how that is recorded):

    * ``freetoken-metal`` and ``magnitude`` document no cache flag.
    * ``vllm_mlx`` and ``mlx_lm`` have no context-window flag: ``--max-kv-size``
      would silently evict the start of long prompts, so it is deliberately
      not used.
    * ``omlx`` has a concurrency flag and ``--no-cache`` for its paged prefix
      cache (on by default), but nothing for the context window.
    * ``magnitude`` documents none of the three.
    * ``ollama`` and ``remote`` (an endpoint that is already running) get no
      flags: Ollama has no cache switch, and a remote service is not ours to
      configure. Any family this module does not know gets none either.

    llama.cpp's ``--ctx-size`` is split between its ``-np`` slots, so it is
    scaled by the user count (see ``llamacpp_context_size``).
    """
    flags: list[str] = []
    n = str(users) if users else None
    if family == "llamacpp":
        if context_length:
            flags += ["--ctx-size", str(llamacpp_context_size(context_length, users))]
        if n:
            flags += ["-np", n, "-kvu"]
        if not prefix_cache:
            flags += ["--no-cache-prompt", "-cram", "0"]
    elif family == "vllm":
        if n:
            flags += ["--max-num-seqs", n]
        if context_length:
            flags += ["--max-model-len", str(context_length)]
        flags.append("--enable-prefix-caching" if prefix_cache else "--no-enable-prefix-caching")
    elif family == "freetoken":
        if n:
            flags += ["--max-running-requests", n]
        if context_length:
            flags += ["--max-seq-len-override", str(context_length)]
        if not prefix_cache:
            flags += ["--cache-type", "naive"]
    elif family == "freetoken-metal":
        if n:
            flags += ["--max-running-requests", n]
        if context_length:
            flags += ["--num-token", str(freetoken_metal_kv_tokens(context_length, users))]
    elif family == "vllm_mlx":
        if n:
            flags += ["--continuous-batching", "--max-num-seqs", n,
                      "--prefill-batch-size", n, "--completion-batch-size", n]
        flags.append("--enable-prefix-cache" if prefix_cache else "--disable-prefix-cache")
    elif family == "mlx_lm":
        if n:
            flags += ["--decode-concurrency", n]
        if not prefix_cache:
            # mlx-lm cannot turn its prompt cache off; one entry is the minimum,
            # so prefill may still come out slightly optimistic.
            flags += ["--prompt-cache-size", "1"]
    elif family == "omlx":
        if n:
            flags += ["--max-concurrent-requests", n]
        if not prefix_cache:
            flags.append("--no-cache")
    return flags


# Flag families configured by the three settings; any other provider is left alone.
MANAGED_FAMILIES = ("llamacpp", "vllm", "freetoken", "freetoken-metal", "vllm_mlx", "mlx_lm",
                    "omlx", "magnitude", "ollama", "remote")

# Families with no flag to bound the context window.
NO_CONTEXT_FLAG_FAMILIES = ("vllm_mlx", "mlx_lm", "omlx", "magnitude", "ollama", "remote")

# Families with no flag to set how many requests are decoded at once.
NO_USERS_FLAG_FAMILIES = ("magnitude", "ollama", "remote")

# Families whose prefix cache has no documented switch: all that can be said of
# a result is that its cache could not be turned off.
CACHE_NOT_CONFIGURABLE_FAMILIES = ("freetoken-metal", "magnitude", "ollama", "remote")


def serving_metadata(family: str | None, users: int | None, prefix_cache: bool,
                     context_length: int | None = None) -> dict[str, object] | None:
    """Effective settings to record with a result, or ``None`` if not managed.

    Shown in the load-testing table so every row states how many users the
    server could decode at once, the context each had and whether prefill was
    cached. Settings the server cannot be given are labelled as such rather
    than reported as a value that was never applied.
    """
    if family not in MANAGED_FAMILIES:
        return None
    if family in CACHE_NOT_CONFIGURABLE_FAMILIES and not prefix_cache:
        cache = "not configurable (no flag documented)"
    elif prefix_cache:
        cache = "enabled"
    elif family == "mlx_lm":
        cache = "minimized (1 entry; cannot be fully disabled)"
    else:
        cache = "disabled"
    if family in NO_CONTEXT_FLAG_FAMILIES:
        context = "not configurable (no context flag)"
    else:
        context = context_length or "provider default"
    if family in NO_USERS_FLAG_FAMILIES:
        concurrency: object = "not configurable (no flag documented)"
    else:
        concurrency = users or "provider default"
    return {"max_concurrent_users": concurrency,
            "max_context_length": context, "prefix_cache": cache}


def freetoken_metal_kv_tokens(context_length: int, users: int | None) -> int:
    """``--num-token`` (total KV cache) so each user can hold ``context_length`` tokens."""
    return context_length * (users or 1)


def llamacpp_context_size(context_length: int, users: int | None) -> int:
    """``--ctx-size`` so each of ``users`` slots keeps ``context_length`` tokens.

    llama.cpp splits ``--ctx-size`` between its ``-np`` slots (and with ``-kvu``
    they share one pool of that size), so it must grow with the user count.
    """
    return context_length * users if users else context_length


# -- what an experiment with load testing may not do ------------------------------------------

_CACHE = ("re-enables a prompt or prefix cache, so every user's identical prompt would skip "
          "prefill and the load test would be optimistic")
_SPECULATION = ("turns on speculative decoding or prompt lookup, which speeds up repeated prompts "
                "and is not what a load test measures")
_PINNED = ("is set by max_concurrent_users / context_length (or MAX_CONCURRENT_USERS / "
           "MAX_CONTEXT_LENGTH), so that every runtime is measured the same way")
_MEMORY = "is set by memory_limit (or MAX_MEMORY), so that every runtime is capped the same way"

# Server flags that would make a load test measure something else. This is a list of
# the ones known, not a proof: a flag that is not here is not vouched for.
LOAD_TEST_FORBIDDEN_FLAGS: dict[str, str] = {
    **dict.fromkeys((
        "--enable-prefix-caching", "--enable-prefix-cache", "--prefix-cache-size", "--prefix-trie-cache",
        "--prefix-trie-cache-size", "--prefix-trie-cache-memory-mb", "--prompt-cache-size",
        "--prompt-cache-bytes", "--cache-memory-mb", "--cache-memory-percent", "--ssd-cache-dir",
        "--paged-ssd-cache-dir", "--paged-ssd-cache-max-size", "--hot-cache-max-size",
        "--hot-cache-write-through", "--warm-prompts", "--cache-prompt", "--cache-reuse", "--cache-ram",
        "-cram", "--cache-type",
    ), _CACHE),
    **dict.fromkeys((
        "--speculative-model", "--speculative-config", "--num-speculative-tokens",
        "--speculative-draft-tensor-parallel-size", "--ngram-prompt-lookup-max", "--ngram-prompt-lookup-min",
        "--draft-model", "--model-draft", "-md", "--draft-max", "--draft-min", "--draft-p-min", "--draft",
        "--num-draft-tokens", "--lookup-cache-static", "--lookup-cache-dynamic", "-lcs", "-lcd",
        "--enable-mtp", "--specprefill-draft-model", "--mllm-draft-model", "--mllm-draft-kind",
        "--default-mllm-draft",
    ), _SPECULATION),
    **dict.fromkeys((
        "--max-num-seqs", "--max-running-requests", "--max-concurrent-requests", "--decode-concurrency",
        "--parallel", "-np", "--max-model-len", "--ctx-size", "-c", "--max-seq-len-override", "--num-token",
        "--prefill-batch-size", "--completion-batch-size", "--kv-unified", "-kvu",
    ), _PINNED),
    **dict.fromkeys((
        "--gpu-memory-utilization", "--memory-guard", "--memory-guard-gb", "--memory-budget-gb",
    ), _MEMORY),
}


def literal_extra_args(raw: object) -> list[str]:
    """The arguments of an ``extra_args`` option as written in an experiment.

    An argument that holds a ``${VAR}`` reference gives nothing here: it is checked once the
    variable is read. The others are checked now.
    """
    if isinstance(raw, str):
        try:
            arguments = shlex.split(raw)
        except ValueError:
            return []  # reported when the option is converted
    elif isinstance(raw, (list, tuple)):
        arguments = [str(arg) for arg in raw]
    else:
        return []
    return [arg for arg in arguments if "${" not in arg]


def _canonical_flag(arg: object) -> str:
    """The flag of ``--flag=value`` the way the denylist spells it.

    argparse-based servers (vLLM, mlx-lm, vllm-mlx) take ``--max_model_len`` for
    ``--max-model-len``. Abbreviations (``--enable-prefix-cach``), config files and
    ``VLLM_*`` / ``LLAMA_ARG_*`` environment variables are not recognised: the denylist can
    only name what it knows.
    """
    flag = str(arg).split("=", 1)[0]
    return flag.replace("_", "-") if flag.startswith("--") else flag


def forbidden_load_test_flags(args: Sequence[str]) -> list[str]:
    """One message per argument that a load-tested server may not be given, with the reason."""
    problems = []
    for arg in args:
        flag = _canonical_flag(arg)
        reason = LOAD_TEST_FORBIDDEN_FLAGS.get(flag)
        if reason:
            problems.append(f"{flag} {reason}")
    return problems


def environment_problems(load_testing: bool) -> list[str]:
    """What is wrong with the serving environment variables for an experiment, one message each.

    A variable that cannot be read is reported with its name. The prefix cache cannot be
    enabled for an experiment with load testing.
    """
    problems = []
    for read in (max_concurrent_users_from_env, max_context_length_from_env, memory_limit_from_env):
        try:
            read()
        except ValueError as exc:
            problems.append(str(exc))
    try:
        cache = prefix_cache_from_env()
    except ValueError as exc:
        problems.append(str(exc))
    else:
        if cache and load_testing:
            problems.append(
                f"{PREFIX_CACHE_ENV} is true, but this experiment has load testing, which is measured with "
                "every prefix cache off (all users send the same prompt). Unset it for this experiment"
            )
    return problems
