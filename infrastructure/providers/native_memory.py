"""Memory used by everything a launched server process has started.

The process that was launched, every process in its group and all of their
descendants are counted, so worker processes are included. Only what comes out
of that process is measured, never host totals.

* macOS: the kernel's physical footprint (including compressed memory) per
  process. Memory is unified there, so it is reported as such.
* Elsewhere: resident set size, plus per-process NVIDIA memory when
  ``nvidia-smi`` reports it.

The CPU time every process has used so far is returned alongside, per process:
the sampler turns the differences between samples into a percentage.
"""

from __future__ import annotations

import ctypes
import functools
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

PS_TIMEOUT_SECONDS = 2
NANOSECONDS = 1e9
MACOS_CPU_SOURCE = "macos_process_rusage"
LINUX_CPU_SOURCE = "linux_proc_stat"
PROC_ROOT = Path("/proc")
# Fields of /proc/<pid>/stat after the command name: state, ppid, ... utime, stime.
_PROC_STAT_UTIME, _PROC_STAT_STIME = 11, 12


class _ProcessRow(NamedTuple):
    pid: int
    ppid: int
    pgid: int
    rss_bytes: int


class _RUsageV0(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in (
            "user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size",
            "resident_size", "phys_footprint", "proc_start_abstime", "proc_exit_abstime",
        )
    ]


def _process_table() -> list[_ProcessRow]:
    output = subprocess.check_output(
        ["ps", "-eo", "pid=,ppid=,pgid=,rss="], text=True, timeout=PS_TIMEOUT_SECONDS
    )
    rows = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 4 and all(field.isdigit() for field in fields):
            pid, ppid, pgid, rss_kib = map(int, fields)
            rows.append(_ProcessRow(pid, ppid, pgid, rss_kib * 1024))
    return rows


def _tree(root_pid: int, rows: list[_ProcessRow]) -> set[int]:
    if not any(row.pid == root_pid for row in rows):
        return set()
    pids = {root_pid} | {row.pid for row in rows if row.pgid == root_pid}
    while True:
        expanded = pids | {row.pid for row in rows if row.ppid in pids}
        if expanded == pids:
            return pids
        pids = expanded


def process_tree_pids(root_pid: int) -> set[int]:
    """``root_pid``, its process group and all their descendants; empty if it is gone."""
    try:
        return _tree(root_pid, _process_table())
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()


class _TimebaseInfo(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


@functools.lru_cache(maxsize=1)
def _mach_ticks_to_seconds() -> float:
    """Seconds per mach tick: 1 on Intel, 125/3 ns on Apple silicon."""
    info = _TimebaseInfo()
    ctypes.CDLL("/usr/lib/libSystem.dylib").mach_timebase_info(ctypes.byref(info))
    return info.numer / info.denom / NANOSECONDS if info.denom else 1 / NANOSECONDS


def _macos_usage(pids: set[int]) -> tuple[int, dict[int, float]] | None:
    """Total physical footprint and per-process CPU seconds of ``pids``."""
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    seconds_per_tick = _mach_ticks_to_seconds()
    footprint, cpu_seconds = 0, {}
    for pid in pids:
        usage = _RUsageV0()
        if libproc.proc_pid_rusage(pid, 0, ctypes.byref(usage)) == 0:  # flavor RUSAGE_INFO_V0
            footprint += usage.phys_footprint
            cpu_seconds[pid] = (usage.user_time + usage.system_time) * seconds_per_tick
    # A process that just exited is simply not counted.
    return (footprint, cpu_seconds) if cpu_seconds else None


def parse_proc_stat_cpu(text: str, ticks_per_second: int) -> float | None:
    """User plus system CPU seconds from one ``/proc/<pid>/stat`` line."""
    # The command name sits in parentheses and may itself contain spaces or ')'.
    _, separator, rest = text.rpartition(")")
    fields = rest.split()
    if not separator or len(fields) <= _PROC_STAT_STIME:
        return None
    try:
        ticks = int(fields[_PROC_STAT_UTIME]) + int(fields[_PROC_STAT_STIME])
    except ValueError:
        return None
    return ticks / ticks_per_second


def _linux_cpu_seconds(pids: set[int]) -> dict[int, float]:
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    cpu_seconds = {}
    for pid in pids:
        try:
            seconds = parse_proc_stat_cpu((PROC_ROOT / str(pid) / "stat").read_text(), ticks_per_second)
        except OSError:
            continue  # exited since the process table was read
        if seconds is not None:
            cpu_seconds[pid] = seconds
    return cpu_seconds


def _nvidia_memory(pids: set[int]) -> int | None:
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            text=True, timeout=PS_TIMEOUT_SECONDS,
        )
        matches = []
        for line in output.splitlines():
            pid_text, size = [value.strip() for value in line.split(",", 1)]
            if int(pid_text) in pids:
                if not size.isdigit():
                    return None
                matches.append(int(size) * 1024**2)
        return sum(matches) if matches else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def process_tree_memory(root_pid: int) -> dict | None:
    """Memory of the tree rooted at ``root_pid``; ``None`` once the process is gone."""
    try:
        rows = _process_table()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    pids = _tree(root_pid, rows)
    if not pids:
        return None
    if sys.platform == "darwin":
        usage = _macos_usage(pids)
        if usage is None:
            return None
        footprint, cpu_seconds = usage
        return {"memory_bytes": footprint, "gpu_bytes": None,
                "type": "Unified", "source": "macos_process_footprint",
                "cpu_seconds": cpu_seconds, "cpu_source": MACOS_CPU_SOURCE,
                "taken_at": time.monotonic()}
    cpu_seconds = _linux_cpu_seconds(pids)
    taken_at = time.monotonic()  # before the slower nvidia-smi query, which would skew a CPU window
    return {"memory_bytes": sum(row.rss_bytes for row in rows if row.pid in pids),
            "gpu_bytes": _nvidia_memory(pids), "type": "Unknown", "source": "native_process_rss",
            "cpu_seconds": cpu_seconds, "cpu_source": LINUX_CPU_SOURCE, "taken_at": taken_at}
