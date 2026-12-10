"""Sample what the managed inference server consumes (memory, CPU time, GPU load), never host totals."""

from __future__ import annotations

import logging
import statistics
import threading
import time

from core.runner.cpu_usage import CPU_WINDOW_SECONDS, CpuUsage  # noqa: F401  (re-exported)

logger = logging.getLogger("benchlab.memory")

P95 = 0.95
SAMPLE_KEYS = ("memory_bytes", "gpu_bytes", "cpu_seconds", "gpu_utilization_percent")


def distribution(values):
    """``(mean, peak, p95)`` of ``values``; all ``None`` when there are none."""
    if not values:
        return None, None, None
    ordered = sorted(values)
    position = (len(ordered) - 1) * P95
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    p95 = ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    return statistics.fmean(ordered), ordered[-1], p95


class MemorySampler:
    """Samples what the managed server consumes: memory, CPU and GPU load."""

    def __init__(self, provider, interval=0.25, clock=time.monotonic):
        self.provider = provider
        self.interval = interval
        self.clock = clock
        self.cpu = CpuUsage()
        self.samples = []
        self.stop_event = threading.Event()
        self.thread = None
        self.baseline = None
        self.final = None

    def sample(self):
        try:
            method = getattr(self.provider, "memory_sample", None)
            value = method() if method else None
            now = self.clock()
            if value and any(value.get(key) is not None for key in SAMPLE_KEYS):
                self.samples.append(value)
                self.cpu.add(value.get("taken_at", now), value)
                return value
        except Exception:  # A telemetry failure must never fail a load test.
            logger.debug("Memory sample unavailable", exc_info=True)

    def start(self):
        self.baseline = self.sample()  # Immediately before the load window.
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_event.wait(self.interval):
            self.sample()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
        if not self.thread or not self.thread.is_alive():
            self.final = self.sample()
        return self.summary()

    def summary(self):
        result = {"memory_type": None, "memory_source": None, "memory_samples": len(self.samples),
                  "memory_interval_seconds": self.interval}
        if self.samples:
            result.update(memory_type=self.samples[0].get("type"),
                          memory_source=self.samples[0].get("source"))
        for source, prefix in (("memory_bytes", "memory"), ("gpu_bytes", "gpu_memory")):
            values = [item[source] for item in self.samples if item.get(source) is not None]
            mean, peak, p95 = distribution(values)
            result.update({f"{prefix}_mean_bytes": mean, f"{prefix}_peak_bytes": peak,
                           f"{prefix}_p95_bytes": p95})
            before = (self.baseline or {}).get(source)
            after = (self.final or {}).get(source)
            result[f"{prefix}_delta_bytes"] = (
                after - before if before is not None and after is not None else None
            )
        result.update(self._cpu_summary())
        result.update(self._gpu_utilization_summary())
        return result

    def _cpu_summary(self):
        _, peak, p95 = distribution(self.cpu.points)
        return {"cpu_mean_percent": self.cpu.mean_percent, "cpu_peak_percent": peak,
                "cpu_p95_percent": p95, "cpu_source": self.cpu.source}

    def _gpu_utilization_summary(self):
        readings = [item for item in self.samples if item.get("gpu_utilization_percent") is not None]
        mean, peak, p95 = distribution([item["gpu_utilization_percent"] for item in readings])
        return {"gpu_utilization_mean_percent": mean, "gpu_utilization_peak_percent": peak,
                "gpu_utilization_p95_percent": p95,
                "gpu_utilization_source": readings[0].get("gpu_utilization_source") if readings else None}
