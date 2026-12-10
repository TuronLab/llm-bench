from types import SimpleNamespace

import pytest

from core.runner.memory_sampler import MemorySampler


def test_sampling_uses_baseline_final_and_peak():
    values = iter([
        {"memory_bytes": 100, "gpu_bytes": 40, "type": "Unified", "source": "test"},
        {"memory_bytes": 300, "gpu_bytes": 80, "type": "Unified", "source": "test"},
        {"memory_bytes": 150, "gpu_bytes": 50, "type": "Unified", "source": "test"},
    ])
    provider = SimpleNamespace(memory_sample=lambda: next(values))
    sampler = MemorySampler(provider, interval=100)
    sampler.start()
    sampler.sample()
    result = sampler.stop()
    assert result["memory_mean_bytes"] == pytest.approx(550 / 3)
    assert result["memory_peak_bytes"] == 300
    assert result["memory_delta_bytes"] == 50
    assert result["gpu_memory_peak_bytes"] == 80
    assert result["memory_type"] == "Unified"


def test_missing_baseline_does_not_invent_a_delta():
    samples = iter([None, {"memory_bytes": 10}, {"memory_bytes": 20}])
    sampler = MemorySampler(SimpleNamespace(memory_sample=lambda: next(samples)), interval=100)
    sampler.start()
    sampler.sample()
    result = sampler.stop()
    assert result["memory_peak_bytes"] == 20
    assert result["memory_delta_bytes"] is None
