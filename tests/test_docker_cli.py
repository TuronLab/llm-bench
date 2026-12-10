"""Docker is driven through its CLI: container memory, image build and cleanup."""

from subprocess import CompletedProcess

import pytest

from infrastructure.providers import docker_cli


def _result(stdout="", returncode=0):
    return CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


@pytest.fixture
def docker(monkeypatch):
    """Records docker invocations and answers them from a table of canned output."""
    calls, answers = [], {}

    def run(args, timeout=30):
        calls.append(list(args))
        for prefix, result in answers.items():
            if tuple(args[: len(prefix)]) == prefix:
                return result
        return _result("", 1)

    monkeypatch.setattr(docker_cli, "_docker", run)
    docker_cli._no_gpu_containers.clear()
    return calls, answers


def test_top_output_is_parsed_into_pids_and_rss():
    text = "PID   RSS\n100   200\n101   300\n"
    assert docker_cli.parse_top(text) == [(100, 200), (101, 300)]


@pytest.mark.parametrize("text", ["", "PID RSS\n", "garbage", "PID RSS\nx y\n"])
def test_unusable_top_output_yields_nothing(text):
    assert docker_cli.parse_top(text) == []


def test_container_memory_sums_rss_and_reports_only_its_own_gpu_processes(docker):
    calls, answers = docker
    answers[("top", "box")] = _result("PID RSS\n100 200\n101 300\n")
    answers[("exec", "box", "ls")] = _result("1\n2\nself\n")
    answers[("exec", "box", "nvidia-smi")] = _result("100, 40\n999, 500\n")
    sample = docker_cli.container_memory("box")
    assert sample["memory_bytes"] == 500 * 1024
    assert sample["gpu_bytes"] == 40 * 1024**2
    assert sample["type"] == "Unknown"
    assert sample["source"] == "container_process_rss"


def test_container_memory_without_a_gpu_reports_no_gpu_bytes(docker):
    _, answers = docker
    answers[("top", "box")] = _result("PID RSS\n100 200\n")
    sample = docker_cli.container_memory("box")
    assert sample["memory_bytes"] == 200 * 1024
    assert sample["gpu_bytes"] is None


def _exec_calls(calls):
    return [call for call in calls if call[0] == "exec"]


def test_a_container_without_nvidia_smi_is_asked_only_once(docker):
    """Every sample used to run two `docker exec`s inside the server being measured."""
    calls, answers = docker
    answers[("top", "box")] = _result("PID RSS\n100 200\n")
    answers[("exec", "box", "nvidia-smi")] = _result("", 127)

    for _ in range(3):
        assert docker_cli.container_memory("box")["gpu_bytes"] is None

    assert [call[2] for call in _exec_calls(calls)] == ["nvidia-smi"]


def test_a_failure_of_nvidia_smi_that_is_not_its_absence_is_retried(docker):
    calls, answers = docker
    answers[("top", "box")] = _result("PID RSS\n100 200\n")
    answers[("exec", "box", "nvidia-smi")] = _result("", 1)

    docker_cli.container_memory("box")
    docker_cli.container_memory("box")

    assert len(_exec_calls(calls)) == 2


def test_removing_a_container_forgets_that_it_had_no_gpu(docker):
    _, answers = docker
    answers[("top", "box")] = _result("PID RSS\n100 200\n")
    answers[("exec", "box", "nvidia-smi")] = _result("", 127)
    docker_cli.container_memory("box")

    docker_cli.remove_container("box")

    assert "box" not in docker_cli._no_gpu_containers


def test_ambiguous_namespace_gpu_pids_are_unavailable():
    # PID 2 is a PID inside the container, not on the host: refuse to guess.
    assert docker_cli.match_gpu_memory({1, 2}, {100, 101}, "2, 40\n") is None


def test_gpu_memory_of_host_pids_is_summed():
    assert docker_cli.match_gpu_memory({1}, {100, 101}, "100, 40\n101, 10\n999, 5\n") == 50 * 1024**2


def test_gpu_memory_with_a_non_numeric_value_is_unavailable():
    assert docker_cli.match_gpu_memory({1}, {100}, "100, [N/A]\n") is None


def test_container_memory_is_none_for_a_missing_container(docker):
    assert docker_cli.container_memory("gone") is None


def test_remove_container_forces_removal(docker):
    calls, _ = docker
    docker_cli.remove_container("box")
    assert calls == [["rm", "-f", "box"]]


def test_container_running_reads_the_inspect_state(docker):
    _, answers = docker
    answers[("inspect",)] = _result("true\n")
    assert docker_cli.container_running("box") is True
    answers[("inspect",)] = _result("false\n")
    assert docker_cli.container_running("box") is False


def test_build_image_skips_an_image_that_exists(docker, tmp_path):
    calls, answers = docker
    answers[("image", "inspect")] = _result("[]")
    docker_cli.ensure_image_built("img:1", tmp_path / "Dockerfile")
    assert not any(call[0] == "build" for call in calls)


def test_build_image_builds_a_missing_image_from_the_dockerfile_folder(docker, tmp_path):
    calls, answers = docker
    answers[("build",)] = _result("built")
    docker_cli.ensure_image_built("img:1", tmp_path / "x.Dockerfile")
    build = next(call for call in calls if call[0] == "build")
    assert build[1:] == ["-t", "img:1", "-f", str(tmp_path / "x.Dockerfile"), str(tmp_path)]


def test_a_failed_build_is_reported(docker, tmp_path):
    with pytest.raises(docker_cli.DockerError, match="img:1"):
        docker_cli.ensure_image_built("img:1", tmp_path / "Dockerfile")


def test_a_failed_removal_is_reported_but_a_missing_container_is_not(docker, caplog):
    calls, answers = docker
    answers[("rm",)] = CompletedProcess(args=[], returncode=1, stdout="", stderr="Error: No such container: box")
    with caplog.at_level("WARNING"):
        docker_cli.remove_container("box")
    assert caplog.text == ""

    answers[("rm",)] = CompletedProcess(args=[], returncode=1, stdout="", stderr="permission denied")
    with caplog.at_level("WARNING"):
        docker_cli.remove_container("box")
    assert "box" in caplog.text and "permission denied" in caplog.text


# -- CPU time ---------------------------------------------------------------


def test_top_cpu_time_is_parsed_from_every_format_ps_prints():
    text = "PID RSS TIME\n100 200 00:00:03\n101 300 1-02:03:04\n102 5 0:07\n"
    assert docker_cli.parse_top_cpu(text) == {100: 3.0, 101: 93784.0, 102: 7.0}


@pytest.mark.parametrize("text", ["", "PID RSS\n100 200\n", "PID RSS TIME\n100 200 soon\n", "garbage"])
def test_top_output_without_usable_cpu_time_yields_nothing(text):
    assert docker_cli.parse_top_cpu(text) == {}


def test_container_memory_also_reports_the_cpu_time_of_its_processes(docker):
    calls, answers = docker
    answers[("top", "box")] = _result("PID RSS TIME\n100 200 00:00:03\n101 300 00:01:00\n")
    sample = docker_cli.container_memory("box")
    assert sample["cpu_seconds"] == {100: 3.0, 101: 60.0}
    assert sample["cpu_source"] == "container_process_time"
    assert sample["cpu_resolution_seconds"] == 1.0
    assert calls[0] == ["top", "box", "-eo", "pid,rss,time"]


def test_a_container_that_does_not_report_cpu_time_still_reports_memory(docker):
    _, answers = docker
    answers[("top", "box")] = _result("PID RSS\n100 200\n")
    sample = docker_cli.container_memory("box")
    assert sample["memory_bytes"] == 200 * 1024
    assert sample.get("cpu_seconds") is None


def test_a_host_ps_that_rejects_the_time_column_still_gives_memory(docker):
    _, answers = docker
    answers[("top", "box", "-eo", "pid,rss,time")] = _result("", 1)
    answers[("top", "box", "-eo", "pid,rss")] = _result("PID RSS\n100 200\n")
    sample = docker_cli.container_memory("box")
    assert sample["memory_bytes"] == 200 * 1024
    assert sample.get("cpu_seconds") is None


def test_the_calls_made_while_sampling_are_short(monkeypatch):
    timeouts = []

    def run(args, timeout=30):
        timeouts.append(timeout)
        if args[0] == "top":
            return _result("PID RSS TIME\n100 200 00:00:01\n")
        return _result("", 127)

    monkeypatch.setattr(docker_cli, "_docker", run)
    docker_cli._no_gpu_containers.clear()
    docker_cli.container_memory("box")
    assert timeouts and max(timeouts) <= 5


def test_a_container_sample_says_when_its_counters_were_read(docker):
    import time

    _, answers = docker
    answers[("top", "box")] = _result("PID RSS TIME\n100 200 00:00:03\n")
    before = time.monotonic()
    sample = docker_cli.container_memory("box")
    assert before <= sample["taken_at"] <= time.monotonic()
