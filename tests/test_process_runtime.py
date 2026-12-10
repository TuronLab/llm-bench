"""Launching, measuring and stopping the server processes started by a launcher."""

import os
import sys
import time

import pytest

from infrastructure.providers.native_memory import process_tree_memory, process_tree_pids
from infrastructure.providers.process_runtime import ManagedProcess

# A parent that starts a grandchild, like a server with worker processes.
PARENT_WITH_CHILD = (
    "import subprocess, sys, time;"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
    "print(child.pid, flush=True);"
    "time.sleep(60)"
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def process():
    started = []

    def make(argv, env=None):
        managed = ManagedProcess(argv, env or dict(os.environ), name="test")
        managed.start()
        started.append(managed)
        return managed

    yield make
    for managed in started:
        managed.stop(timeout=2)


def _grandchild_pid(managed) -> int:
    assert _wait_for(lambda: managed.logs().strip())
    return int(managed.logs().split()[0])


def test_logs_capture_stdout_and_stderr(process):
    managed = process([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"])
    assert _wait_for(lambda: not managed.running)
    assert "out" in managed.logs() and "err" in managed.logs()
    assert managed.returncode == 0


def test_logs_keep_only_the_requested_tail(process):
    managed = process([sys.executable, "-c", "print('\\n'.join(str(i) for i in range(50)))"])
    assert _wait_for(lambda: not managed.running)
    assert managed.logs(tail=3).splitlines() == ["47", "48", "49"]


def test_stop_ends_the_whole_process_group(process):
    managed = process([sys.executable, "-c", PARENT_WITH_CHILD])
    grandchild = _grandchild_pid(managed)
    assert _alive(grandchild)
    managed.stop(timeout=5)
    assert not managed.running
    assert _wait_for(lambda: not _alive(grandchild))


def test_stop_kills_a_process_that_ignores_sigterm(process):
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"
    managed = process([sys.executable, "-c", code])
    assert _wait_for(lambda: "ready" in managed.logs())
    managed.stop(timeout=0.5)
    assert not managed.running


def test_stop_is_idempotent(process):
    managed = process([sys.executable, "-c", "import time; time.sleep(60)"])
    managed.stop(timeout=2)
    managed.stop(timeout=2)
    assert not managed.running


def test_a_missing_executable_is_a_clear_error():
    managed = ManagedProcess(["definitely-not-an-installed-program"], dict(os.environ), name="x")
    with pytest.raises(OSError, match="definitely-not-an-installed-program"):
        managed.start()


def test_the_environment_is_passed_to_the_process(process):
    managed = process([sys.executable, "-c", "import os; print(os.environ['BENCH_TEST'])"],
                      {**os.environ, "BENCH_TEST": "hello"})
    assert _wait_for(lambda: "hello" in managed.logs())


def test_tree_covers_every_process_started_by_the_launched_one(process):
    managed = process([sys.executable, "-c", PARENT_WITH_CHILD])
    grandchild = _grandchild_pid(managed)
    assert {managed.pid, grandchild} <= process_tree_pids(managed.pid)


def test_tree_memory_counts_the_launched_process_and_its_children(process):
    managed = process([sys.executable, "-c", PARENT_WITH_CHILD])
    _grandchild_pid(managed)
    single = process([sys.executable, "-c", "import time; time.sleep(60)"])
    time.sleep(0.3)
    tree, alone = process_tree_memory(managed.pid), process_tree_memory(single.pid)
    assert tree["memory_bytes"] > alone["memory_bytes"] > 0
    assert tree["source"] in {"native_process_rss", "macos_process_footprint"}
    expected_type = "Unified" if sys.platform == "darwin" else "Unknown"
    assert tree["type"] == expected_type


def test_tree_memory_is_unavailable_once_the_process_is_gone(process):
    managed = process([sys.executable, "-c", "pass"])
    assert _wait_for(lambda: not managed.running)
    assert process_tree_memory(managed.pid) is None


# -- cleanup when the orchestrator itself exits ----------------------------


def test_a_started_process_is_known_until_it_is_stopped(process):
    from infrastructure.providers import process_runtime

    managed = process([sys.executable, "-c", "import time; time.sleep(60)"])

    assert managed in process_runtime.live_processes()
    managed.stop(timeout=2)
    assert managed not in process_runtime.live_processes()


def test_stopping_everything_at_exit_terminates_every_live_process(process):
    from infrastructure.providers import process_runtime

    first = process([sys.executable, "-c", "import time; time.sleep(60)"])
    second = process([sys.executable, "-c", "import time; time.sleep(60)"])
    pids = [first.pid, second.pid]

    process_runtime.stop_all(timeout=2)

    assert _wait_for(lambda: not any(_alive(pid) for pid in pids))
    assert process_runtime.live_processes() == []


def test_the_cleanup_hook_runs_when_the_process_is_stopped(process):
    ran = []
    managed = ManagedProcess([sys.executable, "-c", "import time; time.sleep(60)"], dict(os.environ),
                             name="hooked", on_stop=lambda: ran.append(True))
    managed.start()

    managed.stop(timeout=2)
    managed.stop(timeout=2)  # a second stop does not run it again

    assert ran == [True]


def test_a_failing_cleanup_hook_does_not_prevent_the_stop(process):
    def explode():
        raise RuntimeError("docker is gone")

    managed = ManagedProcess([sys.executable, "-c", "import time; time.sleep(60)"], dict(os.environ),
                             name="hooked", on_stop=explode)
    managed.start()
    pid = managed.pid

    managed.stop(timeout=2)

    assert not _alive(pid)


def test_the_exit_cleanup_is_registered_with_atexit():
    import atexit  # noqa: F401  (the hook is registered at import; assert via the module's flag)
    from infrastructure.providers import process_runtime

    assert process_runtime.EXIT_CLEANUP_REGISTERED is True
