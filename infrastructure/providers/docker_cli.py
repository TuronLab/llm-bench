"""Docker, driven through its command-line client.

The orchestrator runs on the host, so a container-based launcher is just a
``docker run`` command it launches like any other. This module covers what
that command does not: cleaning up the named container, measuring it (the
``docker run`` client's own process tree does not contain the model server, which
the Docker daemon starts) and building a bundled image.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional, Sequence

logger = logging.getLogger("benchlab.providers.docker")

_build_lock = threading.Lock()
_BUILD_TIMEOUT_SECONDS = 3600
_EXIT_UNAVAILABLE = 127
_EXEC_COMMAND_NOT_FOUND = (126, 127)  # what `docker exec` returns for a program the image lacks
CPU_SOURCE = "container_process_time"
CPU_RESOLUTION_SECONDS = 1.0  # `ps` TIME only has whole seconds
SAMPLE_TIMEOUT_SECONDS = 5  # every call made while sampling: a stalled daemon must not stall the sampler

# Containers known to have no nvidia-smi: asking again on every memory sample
# would run two extra processes inside the very server being measured.
_no_gpu_containers: set[str] = set()
_no_gpu_lock = threading.Lock()


class DockerError(RuntimeError):
    pass


def _docker(args: Sequence[str], timeout: float = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(["docker", *args], _EXIT_UNAVAILABLE, "", str(exc))


def docker_available() -> bool:
    """True when the Docker client can reach a running daemon."""
    return _docker(["version", "--format", "{{.Server.Version}}"], timeout=15).returncode == 0


def docker_memory_bytes() -> Optional[int]:
    """Memory the Docker engine has (on a Mac, its VM), which is all a container can ever use."""
    result = _docker(["info", "--format", "{{.MemTotal}}"], timeout=15)
    text = (result.stdout or "").strip()
    return int(text) if result.returncode == 0 and text.isdigit() and int(text) > 0 else None


def remove_container(name: str) -> None:
    """Force-remove a container; a container that does not exist is not an error.

    A removal that fails for another reason is reported: the next model would
    otherwise start beside a container that may still hold the GPU.
    """
    result = _docker(["rm", "-f", name])
    with _no_gpu_lock:
        _no_gpu_containers.discard(name)
    if result.returncode != 0 and "No such container" not in (result.stderr or ""):
        logger.warning("Could not remove container %s: %s", name, (result.stderr or "").strip())


def container_running(name: str) -> bool:
    result = _docker(["inspect", "-f", "{{.State.Running}}", name])
    return result.returncode == 0 and result.stdout.strip() == "true"


def container_logs(name: str, tail: int = 200) -> str:
    result = _docker(["logs", "--tail", str(tail), name])
    return (result.stdout + result.stderr) if result.returncode == 0 else ""


def ensure_image_built(image: str, dockerfile: Path) -> None:
    """Build a bundled image once, using the Dockerfile's folder as the build context."""
    with _build_lock:
        if _docker(["image", "inspect", image]).returncode == 0:
            return
        logger.info("Building provider image %s from %s", image, dockerfile)
        result = _docker(
            ["build", "-t", image, "-f", str(dockerfile), str(dockerfile.parent)],
            timeout=_BUILD_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise DockerError(f"Failed to build provider image '{image}': {result.stderr.strip()[-2000:]}")


def parse_top(text: str) -> list[tuple[int, int]]:
    """``(pid, rss_kib)`` rows from ``docker top <name> -eo pid,rss``."""
    lines = [line.split() for line in text.strip().splitlines()]
    if not lines:
        return []
    header = [column.upper() for column in lines[0]]
    if "PID" not in header or "RSS" not in header:
        return []
    pid_col, rss_col = header.index("PID"), header.index("RSS")
    rows = []
    for fields in lines[1:]:
        try:
            rows.append((int(fields[pid_col]), int(fields[rss_col])))
        except (ValueError, IndexError):
            continue
    return rows


def _cpu_time_seconds(text: str) -> Optional[float]:
    """Seconds in a ``ps`` TIME value: ``[DD-]HH:MM:SS`` or ``M:SS``."""
    days, _, clock = text.rpartition("-")
    parts = clock.split(":")
    try:
        numbers = [int(part) for part in parts]
        days_value = int(days) if days else 0
    except ValueError:
        return None
    if len(numbers) not in (2, 3):
        return None
    hours, minutes, seconds = ([0] if len(numbers) == 2 else []) + numbers
    return float(((days_value * 24 + hours) * 60 + minutes) * 60 + seconds)


def parse_top_cpu(text: str) -> dict[int, float]:
    """``{pid: cpu_seconds}`` from ``docker top <name> -eo pid,rss,time``."""
    lines = [line.split() for line in text.strip().splitlines()]
    if not lines:
        return {}
    header = [column.upper() for column in lines[0]]
    if "PID" not in header or "TIME" not in header:
        return {}
    pid_col, time_col = header.index("PID"), header.index("TIME")
    cpu_seconds = {}
    for fields in lines[1:]:
        try:
            seconds = _cpu_time_seconds(fields[time_col])
            if seconds is not None:
                cpu_seconds[int(fields[pid_col])] = seconds
        except (ValueError, IndexError):
            continue
    return cpu_seconds


def match_gpu_memory(local_pids: set[int], host_pids: set[int], smi_output: str) -> Optional[int]:
    """Bytes of NVIDIA memory used by ``host_pids``, from ``nvidia-smi`` output.

    NVML normally reports host PIDs, but some drivers expose namespace PIDs.
    An ambiguous mapping is refused rather than attributing another process's
    memory to this container.
    """
    matches = []
    try:
        for line in smi_output.splitlines():
            pid_text, memory_text = [part.strip() for part in line.split(",", 1)]
            pid = int(pid_text)
            if pid in local_pids and pid not in host_pids:
                return None
            if pid in host_pids:
                if not memory_text.isdigit():
                    return None
                matches.append(int(memory_text) * 1024**2)
    except ValueError:
        return None
    return sum(matches) if matches else None


def _container_gpu_memory(name: str, host_pids: set[int]) -> Optional[int]:
    with _no_gpu_lock:
        if name in _no_gpu_containers:
            return None
    smi = _docker(["exec", name, "nvidia-smi", "--query-compute-apps=pid,used_memory",
                   "--format=csv,noheader,nounits"], timeout=SAMPLE_TIMEOUT_SECONDS)
    if smi.returncode != 0:
        if smi.returncode in _EXEC_COMMAND_NOT_FOUND:
            with _no_gpu_lock:
                _no_gpu_containers.add(name)
        return None
    proc = _docker(["exec", name, "ls", "/proc"], timeout=SAMPLE_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        return None
    local_pids = {int(value) for value in proc.stdout.split() if value.isdigit()}
    return match_gpu_memory(local_pids, host_pids, smi.stdout)


def container_memory(name: str) -> Optional[dict]:
    """Summed resident memory of a container's processes, never host totals."""
    top = _docker(["top", name, "-eo", "pid,rss,time"], timeout=SAMPLE_TIMEOUT_SECONDS)
    if top.returncode != 0:  # a host `ps` without the TIME column must not lose the memory too
        top = _docker(["top", name, "-eo", "pid,rss"], timeout=SAMPLE_TIMEOUT_SECONDS)
    taken_at = time.monotonic()
    if top.returncode != 0:
        return None
    rows = parse_top(top.stdout)
    if not rows:
        return None
    host_pids = {pid for pid, _ in rows}
    sample = {
        "memory_bytes": sum(rss for _, rss in rows) * 1024,
        "gpu_bytes": _container_gpu_memory(name, host_pids),
        "type": "Unknown",
        "source": "container_process_rss",
        "taken_at": taken_at,
    }
    cpu_seconds = parse_top_cpu(top.stdout)
    if not cpu_seconds:
        return sample
    # `ps` prints whole seconds, so the sampler averages over longer windows.
    return {**sample, "cpu_seconds": cpu_seconds, "cpu_source": CPU_SOURCE,
            "cpu_resolution_seconds": CPU_RESOLUTION_SECONDS}
