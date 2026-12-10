"""How busy the GPU is while a server is being measured.

The figure is device-wide: neither ``ioreg`` nor ``nvidia-smi`` attribute
utilisation to a process, so anything else using the GPU is counted too. It is
only reported when the measured server can be using that GPU at all (see
:func:`gpu_serves_process`), and its source says that it is a device reading.
"""

from __future__ import annotations

import re
import subprocess
import sys
from typing import Optional

PROBE_TIMEOUT_SECONDS = 2
MACOS_SOURCE = "macos_ioreg_device"
NVIDIA_SOURCE = "nvidia_smi_device"

_IOREG_UTILIZATION = re.compile(r'"Device Utilization %"\s*=\s*(\d+)')


def _query(command: list[str]) -> Optional[str]:
    try:
        return subprocess.check_output(
            command, text=True, timeout=PROBE_TIMEOUT_SECONDS, stderr=subprocess.DEVNULL
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _mean(values: list[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def parse_ioreg_utilization(text: str) -> Optional[float]:
    """Mean ``Device Utilization %`` of the accelerators in ``ioreg`` output."""
    return _mean([float(value) for value in _IOREG_UTILIZATION.findall(text)])


def parse_nvidia_utilization(text: str) -> Optional[float]:
    """Mean utilisation over the GPUs ``nvidia-smi`` reports one percentage for."""
    return _mean([float(line) for line in map(str.strip, text.splitlines()) if line.isdigit()])


def gpu_utilization() -> Optional[dict]:
    """The device-wide GPU load now, or ``None`` when it cannot be read."""
    if sys.platform == "darwin":
        output = _query(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"])
        percent, source = parse_ioreg_utilization(output or ""), MACOS_SOURCE
    else:
        output = _query(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"])
        percent, source = parse_nvidia_utilization(output or ""), NVIDIA_SOURCE
    if percent is None:
        return None
    return {"gpu_utilization_percent": percent, "gpu_utilization_source": source}


def gpu_serves_process(sample: dict, in_container: bool) -> bool:
    """Whether the device's load can be put down to the measured server.

    On a unified-memory Mac every process shares the one GPU, but the Linux VM
    that runs Docker there cannot reach it. Elsewhere the server has to hold
    NVIDIA memory; a CPU-only server on a GPU machine is not what keeps it busy.
    """
    if sys.platform == "darwin":
        return not in_container
    return sample.get("gpu_bytes") is not None
