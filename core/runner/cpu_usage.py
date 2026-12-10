"""CPU percentage of a server from the CPU time its processes have used.

100% is one core fully busy, so a multi-threaded server can exceed it. The
samples carry cumulative CPU seconds per process; what the server used between
two samples is the growth of those counters:

* a process that appeared in between has used all its seconds in that interval,
* one that exited is no longer visible and is not counted,
* a counter that went backwards is a pid that was reused, and starts again,
* no process can have used more than the time that passed times the machine's cores, which
  also keeps a pid that vanished for one sample and came back from counting its whole history.

The mean is the CPU used over the time that passed. The peak and the 95th
percentile are taken over windows of at least ``CPU_WINDOW_SECONDS``, because a
single 0.25 s interval says more about sampling jitter than about load, and
longer still for sources that only count whole seconds.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

CPU_WINDOW_SECONDS = 1.0
RESOLUTION_WINDOWS = 3  # a window spans this many ticks of a coarse source
PERCENT = 100.0


def _used_between(previous: Mapping[int, float], current: Mapping[int, float], ceiling: float) -> float:
    return sum(
        min(seconds - previous[pid] if pid in previous and seconds >= previous[pid] else seconds, ceiling)
        for pid, seconds in current.items()
    )


class CpuUsage:
    def __init__(self) -> None:
        self.source: Optional[str] = None
        self._previous: Optional[tuple[float, Mapping[int, float]]] = None
        self._used = self._elapsed = 0.0
        self._window_used = self._window_elapsed = 0.0
        self._windows: list[tuple[float, float]] = []  # (cpu seconds, seconds) of each closed window

    def add(self, now: float, sample: Mapping) -> None:
        seconds = sample.get("cpu_seconds")
        if not seconds:
            return
        if self.source is None:
            self.source = sample.get("cpu_source")
        previous = self._previous
        if previous is None:
            self._previous = (now, seconds)
            return
        elapsed = now - previous[0]
        if elapsed <= 0:
            return  # no time passed: keep the older sample as the reference
        used = _used_between(previous[1], seconds, elapsed * (os.cpu_count() or 1))
        self._previous = (now, seconds)
        self._used += used
        self._elapsed += elapsed
        self._close_window(used, elapsed, float(sample.get("cpu_resolution_seconds") or 0.0))

    def _close_window(self, used: float, elapsed: float, resolution: float) -> None:
        self._window_used += used
        self._window_elapsed += elapsed
        if self._window_elapsed >= max(CPU_WINDOW_SECONDS, RESOLUTION_WINDOWS * resolution):
            self._windows.append((self._window_used, self._window_elapsed))
            self._window_used = self._window_elapsed = 0.0

    @property
    def mean_percent(self) -> Optional[float]:
        return self._used / self._elapsed * PERCENT if self._elapsed else None

    @property
    def points(self) -> list[float]:
        """Window percentages.

        What is left after the last full window joins it, so the end of the run is not dropped
        from the peak while it is in the mean; a run shorter than one window is a single point.
        """
        windows = list(self._windows)
        if self._window_elapsed:
            if windows:
                used, elapsed = windows.pop()
                windows.append((used + self._window_used, elapsed + self._window_elapsed))
            else:
                windows.append((self._window_used, self._window_elapsed))
        return [used / elapsed * PERCENT for used, elapsed in windows]
