"""Concurrent streaming requests for measuring OpenAI-compatible model endpoints."""

from __future__ import annotations

import base64
import json
import mimetypes
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from core.runner.harness_runner import _resources, metric_provider_options
from core.runner.memory_sampler import MemorySampler
from infrastructure.providers.base import Provider, ProviderError
from infrastructure.storage.schemas import LoadTestingConfig, LoadTestingModeConfig, LoadTestingResult


def run_load_testing_test(
    provider: Provider,
    model: str,
    config: LoadTestingConfig,
    concurrent_users: int,
    mode: LoadTestingModeConfig,
    generation=None,
    served_model: str | None = None,
) -> LoadTestingResult:
    """Run a burst of concurrent streaming requests and summarize its performance.

    ``model`` is the name the result is stored under; ``served_model`` is the id
    the server is asked for, when it calls the model something else.
    """
    request_model = served_model or model
    endpoint = provider.endpoint().rstrip("/")
    if not endpoint:
        raise ProviderError("LoadTesting tests require a provider with an OpenAI-compatible HTTP endpoint")
    input_text = _load_input(mode.input)
    if mode.input_repetitions > 1:
        input_text = _repeat_input(input_text, mode.input_repetitions)
    configured_generation = {key: value for key, value in (generation or {}).items() if value is not None}
    generation = {
        "temperature": config.temperature,
        "top_p": 1,
        "max_tokens": config.max_output_tokens,
        **configured_generation,
    }

    total_requests = concurrent_users * config.requests_per_user
    safe_options = metric_provider_options(provider.config.recorded)
    options = provider.config.options
    device = options.get("device")
    if device is None:
        resources = getattr(provider, "resource_info", None) or _resources()
        device = resources.get("gpu") or resources.get("cpu") or "unknown"
    extra_conf = {
        "mode": mode.name,
        "input": mode.input,
        "input_repetitions": mode.input_repetitions,
    }
    if getattr(provider, "runtime_version", None):
        extra_conf["runtime_version"] = provider.runtime_version
    # How many users the server could decode at once and whether prefill was
    # cached: without this a queued or cache-assisted run looks like any other.
    extra_conf.update(getattr(provider, "serving_info", None) or {})
    if mode.image:
        extra_conf["image"] = mode.image
    if configured_generation:
        extra_conf["generation"] = configured_generation
    if safe_options:
        extra_conf["provider_options"] = safe_options
    result_kwargs = {
        "model": model,
        # The provider column identifies the implementation, not a custom
        # provider instance/experiment name.
        "provider": provider.config.type,
        "concurrent_users": concurrent_users,
        "mode": mode.name,
        "input": mode.input,
        "prompt": input_text,
        "input_filename": Path(unquote(urlparse(mode.input).path)).name
        if mode.input.startswith("file://")
        else None,
        "max_output_tokens": generation["max_tokens"],
        "requests_per_user": config.requests_per_user,
        "provider_options": safe_options,
        "metadata": {
            "common": {
                key: value
                for key, value in {
                    "device": device,
                    "mode": mode.name,
                    "max_output_tokens": generation["max_tokens"],
                    "requests_per_user": config.requests_per_user,
                    "temperature": generation["temperature"],
                    "timeout_seconds": config.timeout_seconds,
                }.items()
                if value not in {0, 1, 128, 120}
            },
            "extra_conf": extra_conf,
            "resources": getattr(provider, "resource_info", None) or _resources(),
        },
    }
    image_data_url = None
    if mode.image:
        compatible, reason = provider.vision_compatibility(request_model)
        result_kwargs["metadata"]["common"]["vision_compatibility"] = reason
        if not compatible:
            return LoadTestingResult(
                **result_kwargs,
                status="Incompatible",
                metrics=_incompatible_metrics(total_requests, reason),
            )
        image_data_url = _load_image_data_url(mode.image)

    start_gate = threading.Event()
    sampler = MemorySampler(provider)
    sampler.start()
    try:
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=concurrent_users) as executor:
            futures = [
                executor.submit(
                    _stream_request, provider, endpoint, request_model, config, input_text,
                    image_data_url, start_gate, generation,
                )
                for _ in range(total_requests)
            ]
            start_gate.set()
            samples = [future.result() for future in as_completed(futures)]
        elapsed = time.monotonic() - started
    finally:
        memory_metrics = sampler.stop()

    successful = [sample for sample in samples if sample["error"] is None]
    ttfts = [sample["ttft_seconds"] for sample in successful if sample["ttft_seconds"] is not None]
    reasoning_ttfts = [
        sample["ttft_reasoning_seconds"] for sample in successful
        if sample["ttft_reasoning_seconds"] is not None
    ]
    latencies = [sample["latency_seconds"] for sample in successful]
    perceived_rates = [
        sample["perceived_tokens_per_second"]
        for sample in successful
        if sample["perceived_tokens_per_second"] is not None
    ]
    output_tokens = sum(sample["output_tokens"] for sample in successful)
    estimated_tokens = any(sample["tokens_estimated"] for sample in successful)
    metrics = {
        **memory_metrics,
        "requests": total_requests,
        "successful_requests": len(successful),
        "failed_requests": total_requests - len(successful),
        "error_rate": (total_requests - len(successful)) / total_requests,
        "wall_time_seconds": elapsed,
        "ttft_mean_seconds": _mean(ttfts),
        "ttft_p50_seconds": _percentile(ttfts, 50),
        "ttft_p95_seconds": _percentile(ttfts, 95),
        "ttft_reasoning_mean_seconds": _mean(reasoning_ttfts),
        "ttft_reasoning_p50_seconds": _percentile(reasoning_ttfts, 50),
        "ttft_reasoning_p95_seconds": _percentile(reasoning_ttfts, 95),
        "reasoning_separated": any(sample["reasoning_separated"] for sample in successful),
        "latency_mean_seconds": _mean(latencies),
        "latency_p50_seconds": _percentile(latencies, 50),
        "latency_p95_seconds": _percentile(latencies, 95),
        "output_tokens": output_tokens,
        "output_tokens_per_second": output_tokens / elapsed if elapsed else 0,
        "perceived_tokens_per_second_mean": _mean(perceived_rates),
        "perceived_tokens_per_second_p50": _percentile(perceived_rates, 50),
        "perceived_tokens_per_second_aggregate": _aggregate_generation_rate(successful),
        "tokens_estimated": estimated_tokens,
        "errors": [sample["error"] for sample in samples if sample["error"]][:5],
    }
    return LoadTestingResult(
        **result_kwargs,
        metrics=metrics,
    )


def _aggregate_generation_rate(samples: list[dict[str, Any]]) -> float | None:
    """Tokens of every request over the window from the first token received to the last one.

    The wait before generation starts (queueing and prompt processing up to the earliest
    first token) is left out, so it shows what the server decodes once it is generating.
    """
    generating = [sample for sample in samples if sample["first_token_at"] is not None]
    if not generating:
        return None
    window = max(sample["finished_at"] for sample in generating) - min(
        sample["first_token_at"] for sample in generating
    )
    tokens = sum(sample["output_tokens"] for sample in generating)
    return tokens / window if window > 0 and tokens else None


def _load_input(value: str) -> str:
    """Return literal text or the UTF-8 contents of a ``file://`` URI."""
    if not value.startswith("file://"):
        return value
    path = _file_uri_path(value)
    if path.suffix.lower() not in {".txt", ".md"}:
        raise ProviderError(f"LoadTesting input file must be .txt or .md: '{path}'")
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProviderError(f"Could not read load_testing input file '{path}': {exc}") from exc


def _repeat_input(input_text: str, repetitions: int) -> str:
    """Build a deterministic long context while making each copy identifiable."""
    if repetitions == 1:
        return input_text
    return "\n\n".join(
        f"## Context segment {index} of {repetitions}\n\n{input_text}" for index in range(1, repetitions + 1)
    )


def _load_image_data_url(value: str) -> str:
    if not value.startswith("file://"):
        raise ProviderError("LoadTesting image must be a file:// URI")
    path = _file_uri_path(value)
    media_type, _ = mimetypes.guess_type(path.name)
    if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
        raise ProviderError(f"LoadTesting image must be PNG, JPEG, WebP, or GIF: '{path}'")
    try:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError as exc:
        raise ProviderError(f"Could not read load_testing image '{path}': {exc}") from exc
    return f"data:{media_type};base64,{encoded}"


def _file_uri_path(value: str) -> Path:
    parsed = urlparse(value)
    path_value = unquote(parsed.path)
    if parsed.netloc in (".", ".."):
        path_value = f"{parsed.netloc}{parsed.path}"
    elif parsed.netloc and parsed.netloc != "localhost":
        path_value = f"//{parsed.netloc}{path_value}"
    return Path(path_value)


def _incompatible_metrics(total_requests: int, reason: str) -> dict[str, Any]:
    """Keep the result shape stable when no vision request is sent."""
    return {
        "requests": total_requests,
        "successful_requests": 0,
        "failed_requests": 0,
        "error_rate": None,
        "wall_time_seconds": None,
        "ttft_mean_seconds": None,
        "ttft_p50_seconds": None,
        "ttft_p95_seconds": None,
        "ttft_reasoning_mean_seconds": None,
        "ttft_reasoning_p50_seconds": None,
        "ttft_reasoning_p95_seconds": None,
        "reasoning_separated": False,
        "latency_mean_seconds": None,
        "latency_p50_seconds": None,
        "latency_p95_seconds": None,
        "output_tokens": 0,
        "output_tokens_per_second": None,
        "perceived_tokens_per_second_mean": None,
        "perceived_tokens_per_second_p50": None,
        "perceived_tokens_per_second_aggregate": None,
        "tokens_estimated": False,
        "errors": [f"Incompatible: {reason}"],
    }


def _stream_request(
    provider: Provider,
    endpoint: str,
    model: str,
    config: LoadTestingConfig,
    input_text: str,
    image_data_url: str | None,
    start_gate: threading.Event,
    generation: dict[str, Any],
) -> dict[str, Any]:
    start_gate.wait()
    headers = {"Authorization": f"Bearer {provider.api_key()}"} if provider.api_key() else {}
    content: str | list[dict[str, Any]] = input_text
    if image_data_url:
        content = [
            {"type": "text", "text": input_text},
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ]
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": generation["max_tokens"],
        "temperature": generation["temperature"],
        **{key: value for key, value in generation.items() if key not in {"temperature", "max_tokens"}},
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    started = time.monotonic()
    # First token of any kind (reasoning or answer) and first visible answer
    # token. They differ only when the server separates reasoning from content.
    first_token_at = None
    first_content_at = None
    text = ""
    reasoning_text = ""
    usage_tokens = None
    try:
        with httpx.stream(
            "POST",
            f"{endpoint}/chat/completions",
            headers=headers,
            json=payload,
            timeout=config.timeout_seconds,
        ) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                event = json.loads(data)
                usage = event.get("usage") or {}
                usage_tokens = usage.get("completion_tokens", usage_tokens)
                for choice in event.get("choices", []):
                    delta = choice.get("delta") or {}
                    reasoning = _delta_text(delta, "reasoning_content") or _delta_text(delta, "reasoning")
                    content = _delta_text(delta, "content")
                    if not (reasoning or content):
                        continue
                    now = time.monotonic()
                    if first_token_at is None:
                        first_token_at = now
                    reasoning_text += reasoning
                    if content:
                        if first_content_at is None:
                            first_content_at = now
                        text += content
        finished = time.monotonic()
        token_count = (
            usage_tokens if isinstance(usage_tokens, int) else len(f"{reasoning_text} {text}".split())
        )
        # Decode speed runs from the first generated token: thinking tokens are
        # part of token_count, so timing from the first visible one would inflate it.
        generation_seconds = finished - first_token_at if first_token_at else None
        return {
            "ttft_seconds": first_content_at - started if first_content_at else None,
            "ttft_reasoning_seconds": first_token_at - started if first_token_at else None,
            "reasoning_separated": bool(reasoning_text),
            "latency_seconds": finished - started,
            "output_tokens": token_count,
            "perceived_tokens_per_second": token_count / generation_seconds if generation_seconds else None,
            # Absolute monotonic times, to merge the requests' generation windows.
            "first_token_at": first_token_at,
            "finished_at": finished,
            "tokens_estimated": usage_tokens is None,
            "error": None,
        }
    except (httpx.HTTPError, json.JSONDecodeError, ValueError) as exc:
        return {
            "ttft_seconds": None,
            "ttft_reasoning_seconds": None,
            "reasoning_separated": False,
            "latency_seconds": time.monotonic() - started,
            "output_tokens": 0,
            "perceived_tokens_per_second": None,
            "first_token_at": None,
            "finished_at": None,
            "tokens_estimated": False,
            "error": str(exc),
        }


def _delta_text(delta: dict[str, Any], key: str) -> str:
    """A streamed delta field as text; null, empty or non-string values count as absent."""
    value = delta.get(key)
    return value if isinstance(value, str) else ""


def _mean(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


def _percentile(values: list[float], percentile: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile / 100
    lower, upper = int(index), min(int(index) + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)
