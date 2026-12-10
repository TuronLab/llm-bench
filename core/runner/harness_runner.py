"""
Thin orchestration layer around `lm-evaluation-harness`.

This module deliberately contains NO benchmarking logic of its own -- it
only builds the correct `lm_eval` CLI invocation for a given provider/model/
benchmark combination, executes it as a subprocess (on this machine, as a child of
the API), captures its JSON output, and normalizes it into a
`BenchmarkResult`. All actual evaluation logic lives inside
lm-evaluation-harness itself, exactly as required.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
import platform
import os
import shutil
import re
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from infrastructure.providers.base import Provider
from infrastructure.storage.paths import LOGS_DIR
from infrastructure.storage.schemas import BenchmarkResult, ResultMetadata

logger = logging.getLogger("benchlab.runner")


class HarnessExecutionError(RuntimeError):
    pass


def _resources() -> dict:
    """Best-effort snapshot of the machine executing the experiment."""
    system = platform.system()
    memory = None
    if system == "Darwin":
        memory = _command_value(["sysctl", "-n", "hw.memsize"])
        memory = round(int(memory) / 1024**3, 2) if memory and memory.isdigit() else None
    elif system == "Windows":
        memory = _command_value(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"])
        memory = round(int(memory) / 1024**3, 2) if memory and memory.isdigit() else None
    else:
        try:
            memory = round(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024**3, 2)
        except (AttributeError, OSError, ValueError):
            pass

    gpu = _command_value(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
    if not gpu and system == "Darwin":
        gpu = _command_value(["system_profiler", "SPDisplaysDataType"])
        gpu = _first_matching_line(gpu, r"^(?:Chipset Model|Chip):\s*(.+)$")
    if not gpu and system == "Windows":
        gpu = _command_value(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_VideoController).Name"])
    if not gpu and system == "Linux":
        gpu = _command_value(["rocm-smi", "--showproductname", "--csv"])
        if not gpu:
            gpu = _command_value(["lspci"])
            gpu = ", ".join(line.strip() for line in (gpu or "").splitlines() if re.search(r"VGA|3D|Display", line, re.I)) or None
    cpu = _command_value(["sysctl", "-n", "machdep.cpu.brand_string"]) if system == "Darwin" else None
    return {"cpu": cpu or platform.processor() or platform.machine(), "cpu_count": os.cpu_count(),
            "ram_gb": memory, "gpu": gpu}


_NON_METRIC_PROVIDER_OPTIONS = {"host", "port", "endpoint", "api_key", "hf_token", "model", "model_path",
                                "download_timeout_seconds"}


def metric_provider_options(options: dict) -> dict:
    return {key: value for key, value in options.items() if key not in _NON_METRIC_PROVIDER_OPTIONS}


def _command_value(command: list[str]) -> str | None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            value = result.stdout.strip()
            return value or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _first_matching_line(value: str | None, pattern: str) -> str | None:
    for line in (value or "").splitlines():
        match = re.search(pattern, line.strip(), re.I)
        if match:
            return match.group(1).strip()
    return None


def _harness_version() -> Optional[str]:
    try:
        out = subprocess.run(
            ["lm_eval", "--version"], capture_output=True, text=True, timeout=15
        )
        return out.stdout.strip() or out.stderr.strip()
    except Exception:  # noqa: BLE001
        return None


def _git_commit() -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() if out.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def build_command(
    provider: Provider,
    model: str,
    benchmark: str,
    output_path: Path,
    extra_args: Optional[dict] = None,
) -> list[str]:
    """
    Construct the `lm_eval` CLI command. `--model` and `--model_args` are
    derived from the provider (provider-agnostic), everything else maps
    directly onto standard lm-evaluation-harness flags.
    """
    cmd = [
        "lm_eval",
        "--model", provider.harness_model_type(),
        "--model_args", provider.harness_model_args(model),
        "--tasks", benchmark,
        "--output_path", str(output_path),
        "--log_samples",
    ]
    extra_args = extra_args or {}
    for key, value in extra_args.items():
        flag = f"--{key}"
        if isinstance(value, bool):
            if value:
                cmd.append(flag)
        elif key == "gen_kw" and isinstance(value, dict):
            # lm-evaluation-harness expects gen_kw as a comma-separated
            # string (for example: temperature=0,top_p=1), not Python's
            # dictionary representation.
            gen_kw = ",".join(f"{arg_key}={arg_value}" for arg_key, arg_value in value.items())
            cmd.extend([flag, gen_kw])
        else:
            cmd.extend([flag, str(value)])
    return cmd


def run_benchmark(
    provider: Provider,
    model: str,
    benchmark: str,
    experiment_id: str,
    job_id: str,
    extra_args: Optional[dict] = None,
    on_log_line: Optional[Callable[[str], None]] = None,
    served_model: Optional[str] = None,
) -> BenchmarkResult:
    """
    Execute a single (model, benchmark) evaluation against `provider`,
    which must already be started and ready.

    `model` is the name the result is stored under; `served_model` is the id the
    server is asked for, when it calls the model something else.

    Streams subprocess output line-by-line to `on_log_line` (used for live
    monitoring) and to a persistent log file under `logs/`.
    """
    output_dir = Path("/tmp/benchlab-harness") / experiment_id / job_id
    output_dir.mkdir(parents=True, exist_ok=True)

    request_model = served_model or model
    cmd = build_command(provider, request_model, benchmark, output_dir, extra_args)
    logger.info("Running lm-evaluation-harness: %s", " ".join(cmd))

    log_path = LOGS_DIR / experiment_id / f"{job_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    start = time.monotonic()
    env = os.environ.copy()
    if provider.config.type == "huggingface":
        from infrastructure.providers.model_downloads import huggingface_cache_dir

        env["HF_HUB_CACHE"] = str(huggingface_cache_dir() / "hub")
    if provider.api_key():
        env["OPENAI_API_KEY"] = provider.api_key()
    with open(log_path, "w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env
        )
        assert process.stdout is not None
        for line in process.stdout:
            log_file.write(line)
            log_file.flush()
            if on_log_line:
                on_log_line(line.rstrip("\n"))
        returncode = process.wait()
    duration = time.monotonic() - start

    if returncode != 0:
        raise HarnessExecutionError(
            f"lm-evaluation-harness exited with code {returncode} for "
            f"model={model} benchmark={benchmark}. See {log_path} for details."
        )

    raw_output = _load_harness_output(output_dir)
    metrics = _extract_metrics(raw_output, benchmark)

    metadata = ResultMetadata(
        model=model,
        # Keep custom instance names out of result presentation; this field
        # is the provider implementation (for example, ``vllm_mlx``).
        provider=provider.config.type,
        benchmark=benchmark,
        timestamp=datetime.utcnow(),
        duration_seconds=duration,
        harness_version=_harness_version(),
        git_commit=_git_commit(),
        execution_config={
            "provider_type": provider.config.type,
            "model_args": provider.harness_model_args(request_model),
            **(extra_args or {}),
        },
        metadata={"common": {k: v for k, v in (extra_args or {}).items() if k in {"temperature", "top_p", "top_k", "p", "k"}},
                  "extra_conf": {"provider_options": metric_provider_options(provider.config.recorded),
                                 **({"runtime_version": provider.runtime_version}
                                    if getattr(provider, "runtime_version", None) else {}),
                                 **{k: v for k, v in (extra_args or {}).items() if k not in {"temperature", "top_p", "top_k", "p", "k"}}},
                  "resources": getattr(provider, "resource_info", None) or _resources()},
    )
    return BenchmarkResult(metadata=metadata, metrics=metrics, raw=raw_output)


def _load_harness_output(output_dir: Path) -> Optional[dict]:
    """lm-evaluation-harness writes `results.json` (or a timestamped variant) under output_path."""
    candidates = sorted(output_dir.rglob("results*.json"))
    if not candidates:
        logger.warning("No results.json found under %s", output_dir)
        return None
    with open(candidates[-1], "r", encoding="utf-8") as fh:
        return json.load(fh)


def _extract_metrics(raw_output: Optional[dict], benchmark: str) -> dict:
    if not raw_output:
        return {}
    results = raw_output.get("results", {})
    task_metrics = results.get(benchmark, {})
    # Filter out the harness's internal bookkeeping keys (e.g. "alias").
    return {k: v for k, v in task_metrics.items() if not k.startswith("_") and k != "alias"}
