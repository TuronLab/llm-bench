from types import SimpleNamespace

import pytest

from core.runner.memory_sampler import MemorySampler
from infrastructure.providers.docker_runtime import DockerContainerRuntime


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


def test_container_memory_filters_gpu_processes():
    class Container:
        def top(self, ps_args):
            return {"Titles": ["PID", "RSS"], "Processes": [["100", "200"], ["101", "300"]]}

        def exec_run(self, command):
            if command[0] == "ls":
                return SimpleNamespace(exit_code=0, output=b"1\n2\nself\n")
            return SimpleNamespace(exit_code=0, output=b"100, 40\n999, 500\n")

    runtime = object.__new__(DockerContainerRuntime)
    runtime._client = SimpleNamespace(containers=SimpleNamespace(get=lambda _: Container()))
    sample = runtime.memory_sample("example")
    assert sample["memory_bytes"] == 500 * 1024
    assert sample["gpu_bytes"] == 40 * 1024**2
    assert sample["type"] == "Unknown"


def test_ambiguous_namespace_gpu_pids_are_unavailable():
    class Container:
        def exec_run(self, command):
            output = b"1\n2\nself\n" if command[0] == "ls" else b"2, 40\n"
            return SimpleNamespace(exit_code=0, output=output)

    assert DockerContainerRuntime._gpu_process_memory(Container(), {100, 101}) is None
