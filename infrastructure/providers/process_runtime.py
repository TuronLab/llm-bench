"""A server process started by the orchestrator, with its log and its whole tree."""

from __future__ import annotations

import atexit
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

logger = logging.getLogger("benchlab.providers.process")

# After the launched process exits, how long its children get to exit on their own.
CHILD_GRACE_SECONDS = 2.0
_POLL_SECONDS = 0.05
# How long each server gets to stop when the orchestrator itself is exiting.
EXIT_STOP_TIMEOUT_SECONDS = 5.0

# Every server started and not yet stopped. The server runs in its own session,
# so it would survive the orchestrator: whoever exits must stop them.
_live: "list[ManagedProcess]" = []
_live_lock = threading.Lock()


def live_processes() -> "list[ManagedProcess]":
    with _live_lock:
        return list(_live)


def stop_all(timeout: float = EXIT_STOP_TIMEOUT_SECONDS) -> None:
    """Stop every server still running (at exit, so none outlives the orchestrator)."""
    for managed in live_processes():
        try:
            managed.stop(timeout=timeout)
        except Exception:  # noqa: BLE001 - keep stopping the others
            logger.exception("Could not stop %s while exiting", managed.name)


atexit.register(stop_all)
EXIT_CLEANUP_REGISTERED = True


class ManagedProcess:
    """One launched command, in its own process group so it can be stopped as a unit."""

    def __init__(self, argv: Sequence[str], env: Mapping[str, str], name: str,
                 on_stop: Optional[Callable[[], None]] = None):
        self.argv = list(argv)
        self.env = dict(env)
        self.name = name
        # Extra cleanup once stopped (removing a container the command created).
        self._on_stop = on_stop
        self._process: Optional[subprocess.Popen] = None
        self._log_path: Optional[Path] = None
        self._final_logs: Optional[str] = None

    @property
    def pid(self) -> Optional[int]:
        return self._process.pid if self._process else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def returncode(self) -> Optional[int]:
        return self._process.poll() if self._process else None

    def start(self) -> None:
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", self.name)
        handle = tempfile.NamedTemporaryFile(
            mode="w", prefix=f"benchlab-{safe_name}-", suffix=".log", delete=False, encoding="utf-8"
        )
        self._log_path = Path(handle.name)
        try:
            self._process = subprocess.Popen(
                self.argv, stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env=self.env, start_new_session=True,
            )
        except OSError as exc:
            self._discard_log()
            raise OSError(f"Could not launch '{self.argv[0]}': {exc}") from exc
        finally:
            handle.close()  # the child holds its own descriptor
        with _live_lock:
            _live.append(self)
        logger.info("Launched %s (pid %s)", self.name, self._process.pid)

    def logs(self, tail: int = 200) -> str:
        if self._final_logs is not None:
            text = self._final_logs
        elif self._log_path and self._log_path.exists():
            text = self._log_path.read_text(encoding="utf-8", errors="replace")
        else:
            return ""
        return "\n".join(text.splitlines()[-tail:])

    def stop(self, timeout: float = 10.0) -> None:
        """Terminate the process and everything it started; safe to call twice."""
        process = self._process
        if process is None:
            return
        try:
            if process.poll() is None:
                self._signal_group(signal.SIGTERM)
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self._signal_group(signal.SIGKILL)
                    process.wait()
            self._wait_for_group(CHILD_GRACE_SECONDS)
            self._signal_group(signal.SIGKILL)  # anything still alive in the group
            self._final_logs = self.logs(tail=10_000)
            self._discard_log()
        finally:
            with _live_lock:
                if self in _live:
                    _live.remove(self)
            self._run_on_stop()

    def _run_on_stop(self) -> None:
        hook, self._on_stop = self._on_stop, None  # at most once
        if hook is None:
            return
        try:
            hook()
        except Exception:  # noqa: BLE001 - the process is already stopped
            logger.exception("Cleanup after stopping %s failed", self.name)

    def _signal_group(self, sig: signal.Signals) -> None:
        try:
            os.killpg(self._process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _wait_for_group(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                os.killpg(self._process.pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(_POLL_SECONDS)

    def _discard_log(self) -> None:
        if self._log_path:
            self._log_path.unlink(missing_ok=True)
            self._log_path = None
