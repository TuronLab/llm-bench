"""Sample only memory attributed to the managed inference server."""

from __future__ import annotations

import logging
import statistics
import threading

logger = logging.getLogger("benchlab.memory")


class MemorySampler:
    def __init__(self, provider, interval=0.25):
        self.provider = provider
        self.interval = interval
        self.samples = []
        self.stop_event = threading.Event()
        self.thread = None
        self.baseline = None
        self.final = None

    def sample(self):
        try:
            method = getattr(self.provider, "memory_sample", None)
            value = method() if method else None
            if value and any(value.get(key) is not None for key in ("memory_bytes", "gpu_bytes")):
                self.samples.append(value)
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
            result[f"{prefix}_mean_bytes"] = statistics.fmean(values) if values else None
            result[f"{prefix}_peak_bytes"] = max(values) if values else None
            ordered = sorted(values)
            if ordered:
                position = (len(ordered) - 1) * 0.95
                lower = int(position)
                upper = min(lower + 1, len(ordered) - 1)
                result[f"{prefix}_p95_bytes"] = (
                    ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
                )
            else:
                result[f"{prefix}_p95_bytes"] = None
            before = (self.baseline or {}).get(source)
            after = (self.final or {}).get(source)
            result[f"{prefix}_delta_bytes"] = (
                after - before if before is not None and after is not None else None
            )
        return result
