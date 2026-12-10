"""One memory cap for every runtime, so a run can simulate a smaller machine.

``MAX_MEMORY`` (or the ``memory_limit`` option of a provider; the variable wins) holds
gigabytes (``16``, ``16GB``) or a percentage of the machine's memory (``50%``). Empty
means no cap: the runtime takes whatever it needs. A gigabyte here is 2**30 bytes.

Each runtime has its own way to honour it, which a launcher template names in its
``memory_limit`` field:

``vllm``
    A fraction of the GPU memory (``--gpu-memory-utilization``).
``vllm_mlx``
    A fraction of the unified memory (``--gpu-memory-utilization``: the Metal allocation
    limit).
``omlx``
    A memory ceiling in GB (``--memory-guard-gb``: oMLX unloads models and refuses
    requests instead of going over it).
``docker``
    A hard container cap (``--memory`` with ``--memory-swap`` equal to it): the kernel
    kills the server if it goes over, which is what a machine that small would do.

A launcher whose server has no way to be capped says why in ``memory_limit_unsupported``;
the limit is then ignored with a warning and the result records "not configurable".

This module only uses the standard library.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NamedTuple, Optional

MAX_MEMORY_ENV = "MAX_MEMORY"
GIB = 1024**3
MECHANISMS = ("vllm", "vllm_mlx", "omlx", "docker")
FRACTION_DECIMALS = 4  # gpu_memory_utilization 0.3333
SIZE_DECIMALS = 4


def plain_number(number: float, decimals: Optional[int] = None) -> str:
    """``number`` with no exponent and no trailing zeros, however large or small it is."""
    value = round(float(number), decimals) if decimals is not None else float(number)
    text = format(Decimal(repr(value)), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text

_LIMIT_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(%|g|gb|gib)?", re.IGNORECASE)
_PROBE_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class MemoryLimit:
    """Either a size in gigabytes or a percentage of the memory, never both."""

    gigabytes: Optional[float] = None
    percent: Optional[float] = None

    def __post_init__(self) -> None:
        if (self.gigabytes is None) == (self.percent is None):
            raise ValueError("a memory limit is either gigabytes or a percentage")

    @property
    def text(self) -> str:
        """The limit written the way ``parse_memory_limit`` reads it back."""
        if self.gigabytes is not None:
            return f"{plain_number(self.gigabytes)}GB"
        return f"{plain_number(self.percent)}%"


def parse_memory_limit(value: Any) -> Optional[MemoryLimit]:
    """A limit from a number (GB), ``"16GB"`` or ``"50%"``; ``None`` when empty."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"memory limit must be a number of GB or a percentage like 50%, got {value!r}")
    match = _LIMIT_PATTERN.fullmatch(str(value).strip())
    if match is None:
        raise ValueError(f"memory limit must be a number of GB (16, 16GB) or a percentage (50%), got {value!r}")
    amount, unit = float(match.group(1)), (match.group(2) or "").lower()
    if not math.isfinite(amount):
        raise ValueError(f"memory limit is too large to be a number, got {str(value)[:20]!r}...")
    if amount <= 0:
        raise ValueError(f"memory limit must be greater than zero, got {value!r}")
    if unit == "%":
        if amount > 100:
            raise ValueError(f"memory limit cannot be more than 100%, got {value!r}")
        return MemoryLimit(percent=amount)
    return MemoryLimit(gigabytes=amount)


def memory_limit_from_env() -> Optional[MemoryLimit]:
    """Read ``MAX_MEMORY``; ``None`` when unset or blank."""
    try:
        return parse_memory_limit(os.environ.get(MAX_MEMORY_ENV))
    except ValueError as exc:
        raise ValueError(f"{MAX_MEMORY_ENV}: {exc}") from None


class MemoryPlan(NamedTuple):
    """How a limit reaches a server: extra command flags, option overrides, and a note for the results."""

    flags: tuple[str, ...]
    options: dict[str, Any]
    description: str


def plan_memory_limit(mechanism: str, limit: MemoryLimit, device_bytes: Optional[int]) -> MemoryPlan:
    """Apply ``limit`` with ``mechanism``; ``device_bytes`` is the memory it is a share of.

    ``device_bytes`` is the GPU memory for ``vllm``, the machine's memory for ``vllm_mlx``
    and ``omlx`` and the Docker VM's memory for ``docker``. It is only needed when the
    limit is not already in the unit the runtime wants.
    """
    if mechanism == "vllm":
        fraction = _fraction(limit, device_bytes, "GPU memory size")
        return MemoryPlan((), {"gpu_memory_utilization": float(plain_number(fraction))},
                          f"{limit.text} (gpu_memory_utilization {plain_number(fraction)})")
    if mechanism == "vllm_mlx":
        fraction = plain_number(_fraction(limit, device_bytes, "memory size"))
        return MemoryPlan(("--gpu-memory-utilization", fraction), {},
                          f"{limit.text} (--gpu-memory-utilization {fraction})")
    if mechanism == "omlx":
        gigabytes = plain_number(_bytes(limit, device_bytes, "memory size") / GIB, SIZE_DECIMALS)
        return MemoryPlan(("--memory-guard-gb", gigabytes), {},
                          f"{limit.text} (--memory-guard-gb {gigabytes})")
    if mechanism == "docker":
        size = _bytes(limit, device_bytes, "Docker memory size")
        return MemoryPlan(("--memory", f"{size}b", "--memory-swap", f"{size}b"), {},
                          f"{limit.text} (docker --memory {plain_number(size / GIB, SIZE_DECIMALS)}GB)")
    raise ValueError(f"unknown memory limit mechanism {mechanism!r}")


def _check_fits(limit: MemoryLimit, device_bytes: Optional[int]) -> None:
    """A size larger than the device has would cap nothing, yet be recorded as applied."""
    if limit.gigabytes is not None and device_bytes and limit.gigabytes * GIB > device_bytes:
        raise ValueError(
            f"{limit.text} is larger than the {plain_number(device_bytes / GIB, 2)}GB available; "
            "ask for less, or leave the limit empty"
        )


def _bytes(limit: MemoryLimit, device_bytes: Optional[int], what: str) -> int:
    if limit.gigabytes is not None:
        _check_fits(limit, device_bytes)
        return int(limit.gigabytes * GIB)
    if not device_bytes:
        raise ValueError(f"cannot turn {limit.text} into a size: the {what} is unknown on this machine")
    return int(device_bytes * limit.percent / 100)


def _fraction(limit: MemoryLimit, device_bytes: Optional[int], what: str) -> float:
    """The share of the device as a fraction, rounded the way it is written on the command line."""
    if limit.percent is not None:
        fraction = limit.percent / 100
    elif not device_bytes:
        raise ValueError(f"cannot turn {limit.text} into a fraction: the {what} is unknown on this machine")
    else:
        _check_fits(limit, device_bytes)
        fraction = limit.gigabytes * GIB / device_bytes
    rounded = round(fraction, FRACTION_DECIMALS)
    if rounded <= 0:
        raise ValueError(f"{limit.text} is too small: it is less than 0.0001 of the {what}")
    return rounded


# -- what the machine has ---------------------------------------------------------------------


def system_memory_bytes() -> Optional[int]:
    """Physical memory of this machine (unified memory on Apple Silicon)."""
    try:
        if sys.platform == "darwin":
            return int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True,
                                               timeout=_PROBE_TIMEOUT_SECONDS))
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def gpu_memory_bytes() -> Optional[int]:
    """Memory of the smallest NVIDIA GPU, which is what a model split across all of them is bound by."""
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=_PROBE_TIMEOUT_SECONDS,
        )
        sizes = [int(line) for line in output.split() if line.isdigit()]
        return min(sizes) * 1024**2 if sizes else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def device_memory_bytes(mechanism: str) -> Optional[int]:
    """The memory a limit is a share of for ``mechanism``, or ``None`` when it cannot be read."""
    if mechanism == "vllm":
        return gpu_memory_bytes()
    if mechanism == "docker":
        from infrastructure.providers import docker_cli  # imported here: docker_cli needs nothing from this module

        return docker_cli.docker_memory_bytes()
    return system_memory_bytes()
