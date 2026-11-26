"""Best-effort RSS and NVIDIA usage for a locally managed process tree."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def process_tree_memory(pid: int) -> dict | None:
    try:
        output = subprocess.check_output(["ps", "-eo", "pid=,ppid=,rss="], text=True, timeout=2)
        rows = [tuple(map(int, line.split())) for line in output.splitlines() if len(line.split()) == 3]
        if not any(row[0] == pid for row in rows):
            return None
        pids = {pid}
        while True:
            expanded = pids | {child for child, parent, _ in rows if parent in pids}
            if expanded == pids:
                break
            pids = expanded
        rss = sum(rss for child, _, rss in rows if child in pids) * 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    gpu = None
    if not Path("/.dockerenv").exists() and os.name == "posix":
        try:
            output = subprocess.check_output([
                "nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"
            ], text=True, timeout=2)
            matches = []
            for line in output.splitlines():
                pid_text, size = [value.strip() for value in line.split(",", 1)]
                if int(pid_text) in pids:
                    if not size.isdigit():
                        matches = []
                        break
                    matches.append(int(size) * 1024**2)
            gpu = sum(matches) if matches else None
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {"memory_bytes": rss, "gpu_bytes": gpu, "type": "Unknown", "source": "native_process_rss"}
