"""CPU and GPU consumption of a load-tested server, per sampling window."""

import os
import sys
import time
from types import SimpleNamespace

import pytest

from core.runner.memory_sampler import CPU_WINDOW_SECONDS, MemorySampler
from infrastructure.providers import gpu_utilization, native_memory
from infrastructure.providers.process_runtime import ManagedProcess


def _scripted_sampler(readings):
    """A sampler fed ``(time, sample)`` pairs, with a clock that follows them."""
    pending = iter(readings)
    now = {}

    def memory_sample():
        now["t"], sample = next(pending)
        return sample

    provider = SimpleNamespace(memory_sample=memory_sample)
    sampler = MemorySampler(provider, interval=100, clock=lambda: now["t"])
    for _ in readings:
        sampler.sample()
    return sampler.summary()


def _cpu(seconds_by_pid, **extra):
    return {"memory_bytes": 1, "cpu_seconds": seconds_by_pid, "cpu_source": "test", **extra}


# -- CPU percentages -----------------------------------------------------------


def test_cpu_is_the_cpu_time_used_divided_by_the_time_that_passed():
    summary = _scripted_sampler([(0.0, _cpu({1: 0.0})), (1.0, _cpu({1: 0.5})),
                                 (2.0, _cpu({1: 1.5})), (3.0, _cpu({1: 2.0}))])
    assert summary["cpu_mean_percent"] == pytest.approx(200 / 3)
    assert summary["cpu_peak_percent"] == pytest.approx(100)
    assert summary["cpu_p95_percent"] == pytest.approx(95)
    assert summary["cpu_source"] == "test"


def test_a_server_using_two_cores_reads_as_two_hundred_percent():
    summary = _scripted_sampler([(0.0, _cpu({1: 0.0, 2: 0.0})), (1.0, _cpu({1: 1.0, 2: 1.0}))])
    assert summary["cpu_mean_percent"] == pytest.approx(200)


def test_a_process_started_between_samples_counts_all_the_cpu_it_used():
    summary = _scripted_sampler([(0.0, _cpu({1: 1.0})), (1.0, _cpu({1: 1.5, 2: 0.4}))])
    assert summary["cpu_mean_percent"] == pytest.approx(90)


def test_a_process_that_exited_is_ignored_rather_than_counted_negative():
    summary = _scripted_sampler([(0.0, _cpu({1: 5.0, 2: 3.0})), (1.0, _cpu({1: 5.5}))])
    assert summary["cpu_mean_percent"] == pytest.approx(50)


def test_a_counter_that_goes_backwards_is_a_reused_pid_and_counts_from_zero():
    summary = _scripted_sampler([(0.0, _cpu({1: 5.0})), (1.0, _cpu({1: 0.2}))])
    assert summary["cpu_mean_percent"] == pytest.approx(20)


def test_the_peak_is_measured_over_a_window_not_over_one_jittery_sample():
    # Alternating 100% and 0% every quarter second is a steady 50%.
    readings = [(0.0, _cpu({1: 0.0}))]
    for step in range(1, 9):
        readings.append((step * 0.25, _cpu({1: 0.25 * ((step + 1) // 2)})))
    summary = _scripted_sampler(readings)
    assert summary["cpu_mean_percent"] == pytest.approx(50)
    assert summary["cpu_peak_percent"] == pytest.approx(50)
    assert CPU_WINDOW_SECONDS == 1.0


def test_a_source_with_coarse_resolution_is_averaged_over_longer_windows():
    # `docker top` only reports whole seconds: 200%, 0%, 100% per second is
    # really a steady 100%, and must not show up as a 200% peak.
    ticks = [0, 2, 2, 3, 5, 5, 6]
    readings = [(float(i), _cpu({1: float(t)}, cpu_resolution_seconds=1.0)) for i, t in enumerate(ticks)]
    summary = _scripted_sampler(readings)
    assert summary["cpu_mean_percent"] == pytest.approx(100)
    assert summary["cpu_peak_percent"] == pytest.approx(100)


def test_a_run_shorter_than_one_window_still_reports_a_peak():
    summary = _scripted_sampler([(0.0, _cpu({1: 0.0})), (0.5, _cpu({1: 0.25}))])
    assert summary["cpu_mean_percent"] == pytest.approx(50)
    assert summary["cpu_peak_percent"] == pytest.approx(50)


def test_samples_without_cpu_leave_the_cpu_metrics_empty():
    summary = _scripted_sampler([(0.0, {"memory_bytes": 1}), (1.0, {"memory_bytes": 2})])
    assert summary["cpu_mean_percent"] is None
    assert summary["cpu_peak_percent"] is None
    assert summary["cpu_p95_percent"] is None
    assert summary["cpu_source"] is None


def test_a_single_sample_is_not_enough_to_measure_cpu():
    summary = _scripted_sampler([(0.0, _cpu({1: 4.0}))])
    assert summary["cpu_mean_percent"] is None


def test_samples_taken_at_the_same_instant_do_not_divide_by_zero():
    summary = _scripted_sampler([(1.0, _cpu({1: 1.0})), (1.0, _cpu({1: 2.0})), (2.0, _cpu({1: 2.5}))])
    assert summary["cpu_mean_percent"] == pytest.approx(150)  # 1.5 cpu-seconds over the 1 s that passed


def test_cpu_alone_is_a_usable_sample():
    summary = _scripted_sampler([(0.0, {"cpu_seconds": {1: 0.0}}), (1.0, {"cpu_seconds": {1: 0.5}})])
    assert summary["cpu_mean_percent"] == pytest.approx(50)
    assert summary["memory_samples"] == 2


# -- GPU utilisation -----------------------------------------------------------


def _gpu(percent, source="test_gpu"):
    return {"memory_bytes": 1, "gpu_utilization_percent": percent, "gpu_utilization_source": source}


def test_gpu_utilisation_is_summarised_like_memory():
    summary = _scripted_sampler([(0.0, _gpu(10)), (1.0, _gpu(90)), (2.0, _gpu(50))])
    assert summary["gpu_utilization_mean_percent"] == pytest.approx(50)
    assert summary["gpu_utilization_peak_percent"] == 90
    assert summary["gpu_utilization_p95_percent"] == pytest.approx(86)
    assert summary["gpu_utilization_source"] == "test_gpu"


def test_samples_without_gpu_utilisation_leave_it_empty():
    summary = _scripted_sampler([(0.0, {"memory_bytes": 1})])
    assert summary["gpu_utilization_mean_percent"] is None
    assert summary["gpu_utilization_peak_percent"] is None
    assert summary["gpu_utilization_p95_percent"] is None
    assert summary["gpu_utilization_source"] is None


def test_a_sample_with_only_gpu_utilisation_is_kept():
    summary = _scripted_sampler([(0.0, {"gpu_utilization_percent": 20.0})])
    assert summary["gpu_utilization_mean_percent"] == 20.0


# -- reading the GPU -----------------------------------------------------------

IOREG = """\
+-o AGXAcceleratorG17X  <class AGXAcceleratorG17X, id 0x100000123, registered, matched, active>
    {
      "IOClass" = "AGXAcceleratorG17X"
      "PerformanceStatistics" = {"Device Utilization %"=37,"In use system memory"=2097152,"Renderer Utilization %"=30,"Tiler Utilization %"=12}
    }
"""


def test_apple_gpu_utilisation_is_read_from_the_device_statistics():
    assert gpu_utilization.parse_ioreg_utilization(IOREG) == 37.0


def test_several_apple_accelerators_are_averaged():
    text = '"Device Utilization %"=10 ... "Device Utilization %" = 30'
    assert gpu_utilization.parse_ioreg_utilization(text) == 20.0


@pytest.mark.parametrize("text", ["", "no statistics here", '"Device Utilization %"=abc'])
def test_unusable_ioreg_output_yields_nothing(text):
    assert gpu_utilization.parse_ioreg_utilization(text) is None


def test_nvidia_utilisation_is_averaged_over_the_gpus():
    assert gpu_utilization.parse_nvidia_utilization("35\n75\n") == 55.0


@pytest.mark.parametrize("text", ["", "[N/A]\n", "garbage"])
def test_unusable_nvidia_output_yields_nothing(text):
    assert gpu_utilization.parse_nvidia_utilization(text) is None


def test_nvidia_gpus_that_do_not_report_are_skipped():
    assert gpu_utilization.parse_nvidia_utilization("[N/A]\n40\n") == 40.0


@pytest.fixture
def commands(monkeypatch):
    """Answers for the two probes, keyed by the executable they run."""
    answers, calls = {}, []

    def query(command):
        calls.append(command[0])
        return answers.get(command[0])

    monkeypatch.setattr(gpu_utilization, "_query", query)
    return answers, calls


def test_the_apple_gpu_is_read_through_ioreg(commands, monkeypatch):
    answers, _ = commands
    answers["ioreg"] = IOREG
    monkeypatch.setattr(gpu_utilization.sys, "platform", "darwin")
    assert gpu_utilization.gpu_utilization() == {
        "gpu_utilization_percent": 37.0, "gpu_utilization_source": "macos_ioreg_device"}


def test_an_nvidia_gpu_is_read_through_nvidia_smi(commands, monkeypatch):
    answers, _ = commands
    answers["nvidia-smi"] = "80\n"
    monkeypatch.setattr(gpu_utilization.sys, "platform", "linux")
    assert gpu_utilization.gpu_utilization() == {
        "gpu_utilization_percent": 80.0, "gpu_utilization_source": "nvidia_smi_device"}


def test_no_reading_means_no_utilisation(commands, monkeypatch):
    monkeypatch.setattr(gpu_utilization.sys, "platform", "linux")
    assert gpu_utilization.gpu_utilization() is None


@pytest.mark.parametrize(("platform", "in_container", "gpu_bytes", "expected"), [
    ("darwin", False, None, True),   # Metal is shared by every process of a unified-memory Mac
    ("darwin", True, None, False),   # the Docker VM on a Mac has no GPU
    ("linux", False, 1024, True),    # the server holds NVIDIA memory
    ("linux", False, None, False),   # CPU-only: the device's load is not the server's
    ("linux", True, 1024, True),
    ("linux", True, None, False),
])
def test_device_load_is_only_reported_when_the_server_uses_the_gpu(
        monkeypatch, platform, in_container, gpu_bytes, expected):
    monkeypatch.setattr(gpu_utilization.sys, "platform", platform)
    sample = {"memory_bytes": 1, "gpu_bytes": gpu_bytes}
    assert gpu_utilization.gpu_serves_process(sample, in_container) is expected


# -- CPU time of real processes ------------------------------------------------

BURN = "while True: pass"
SLEEP = "import time; time.sleep(60)"


@pytest.fixture
def process():
    started = []

    def make(code):
        managed = ManagedProcess([sys.executable, "-c", code], dict(os.environ), name="test")
        managed.start()
        started.append(managed)
        return managed

    yield make
    for managed in started:
        managed.stop(timeout=2)


def _cpu_seconds(managed) -> float:
    return sum(process_cpu for process_cpu in native_memory.process_tree_memory(managed.pid)["cpu_seconds"].values())


def test_cpu_time_of_a_busy_process_grows_with_the_time_it_works(process):
    busy = process(BURN)
    time.sleep(0.3)
    before = _cpu_seconds(busy)
    time.sleep(0.6)
    used = _cpu_seconds(busy) - before
    assert 0.15 < used < 1.5  # one core for about 0.6 s, with room for a loaded machine


def test_cpu_time_of_an_idle_process_barely_moves(process):
    idle = process(SLEEP)
    time.sleep(0.3)
    before = _cpu_seconds(idle)
    time.sleep(0.5)
    assert _cpu_seconds(idle) - before < 0.1


def test_the_tree_reports_its_cpu_source_and_one_entry_per_process(process):
    sample = native_memory.process_tree_memory(process(SLEEP).pid)
    assert sample["cpu_source"] in {"macos_process_rusage", "linux_proc_stat"}
    assert all(isinstance(pid, int) and seconds >= 0 for pid, seconds in sample["cpu_seconds"].items())


PROC_STAT = "123 (my (odd) name) S 1 123 123 0 -1 4194560 100 0 0 0 250 50 0 0 20 0 1 0 100 1000 100"


def test_linux_cpu_time_is_user_plus_system_ticks_even_for_odd_process_names():
    assert native_memory.parse_proc_stat_cpu(PROC_STAT, ticks_per_second=100) == 3.0


@pytest.mark.parametrize("text", ["", "123 (x)", "123 (x) S 1 2", "123 (x) S " + "a " * 20])
def test_a_proc_stat_line_that_cannot_be_read_yields_nothing(text):
    assert native_memory.parse_proc_stat_cpu(text, ticks_per_second=100) is None


# -- the Linux branch, exercised against a fake /proc ----------------------------


@pytest.fixture
def fake_proc(tmp_path, monkeypatch):
    monkeypatch.setattr(native_memory, "PROC_ROOT", tmp_path)
    monkeypatch.setattr(native_memory.os, "sysconf", lambda name: 100)

    def add(pid, line):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(line)

    return add


def test_linux_reports_the_cpu_time_of_every_process_still_there(fake_proc):
    fake_proc(10, PROC_STAT)  # 250 + 50 ticks of 10 ms
    fake_proc(11, PROC_STAT.replace("250 50", "100 0"))
    assert native_memory._linux_cpu_seconds({10, 11, 12}) == {10: 3.0, 11: 1.0}  # 12 has exited


def test_linux_skips_a_process_whose_stat_cannot_be_read(fake_proc):
    fake_proc(10, "garbage")
    assert native_memory._linux_cpu_seconds({10}) == {}


def test_the_linux_sample_carries_cpu_seconds_and_its_source(fake_proc, monkeypatch):
    fake_proc(10, PROC_STAT)
    monkeypatch.setattr(native_memory.sys, "platform", "linux")
    monkeypatch.setattr(native_memory, "_process_table", lambda: [native_memory._ProcessRow(10, 1, 10, 4096)])
    monkeypatch.setattr(native_memory, "_nvidia_memory", lambda pids: None)
    sample = native_memory.process_tree_memory(10)
    assert sample["cpu_seconds"] == {10: 3.0}
    assert sample["cpu_source"] == "linux_proc_stat"
    assert sample["memory_bytes"] == 4096


# -- reviewer findings -----------------------------------------------------------------------


def test_the_time_the_counters_were_read_wins_over_the_time_the_probe_returned():
    # The second probe took 0.9 s to come back; its counters were read at taken_at.
    readings = [(0.0, _cpu({1: 0.0}, taken_at=0.0)), (1.9, _cpu({1: 1.0}, taken_at=1.0))]
    assert _scripted_sampler(readings)["cpu_mean_percent"] == pytest.approx(100)


def test_the_last_partial_window_is_part_of_the_peak():
    # 2 s at 10%, then 0.9 s at 100%: the peak must not be lower than the mean.
    summary = _scripted_sampler([(0.0, _cpu({1: 0.0})), (1.0, _cpu({1: 0.1})), (2.0, _cpu({1: 0.2})),
                                 (2.9, _cpu({1: 1.1}))])
    assert summary["cpu_mean_percent"] == pytest.approx(1.1 / 2.9 * 100)
    assert summary["cpu_peak_percent"] >= summary["cpu_mean_percent"]


def test_a_process_cannot_have_used_more_cpu_than_the_machine_has(monkeypatch):
    # A pid that vanishes for one sample and comes back with its whole history must not count in full.
    monkeypatch.setattr("core.runner.cpu_usage.os.cpu_count", lambda: 4)
    summary = _scripted_sampler([(0.0, _cpu({1: 500.0})), (1.0, _cpu({2: 1.0})),
                                 (2.0, _cpu({1: 500.0, 2: 1.5}))])
    assert summary["cpu_mean_percent"] == pytest.approx((1.0 + 4.0 + 0.5) / 2 * 100)
    assert summary["cpu_peak_percent"] < 1000


def test_the_real_cpu_count_is_never_zero_when_it_cannot_be_read(monkeypatch):
    monkeypatch.setattr("core.runner.cpu_usage.os.cpu_count", lambda: None)
    summary = _scripted_sampler([(0.0, _cpu({1: 0.0})), (1.0, _cpu({1: 0.5}))])
    assert summary["cpu_mean_percent"] == pytest.approx(50)


def test_a_real_sample_says_when_its_counters_were_read(process):
    before = time.monotonic()
    sample = native_memory.process_tree_memory(process(SLEEP).pid)
    assert before <= sample["taken_at"] <= time.monotonic()
