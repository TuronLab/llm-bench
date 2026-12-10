"""
File-backed persistence for experiment state.

Experiments (definitions, derived jobs, statuses, timestamps) are written to
`experiments/<id>.json` on every mutation. This is deliberately simple (no
external database required) while still satisfying the requirement that
experiment history survives API service restarts. Swapping this for a real
database later only requires reimplementing this module's interface.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Optional

from infrastructure.storage.paths import EXPERIMENTS_DIR, ensure_directories
from infrastructure.storage.schemas import ExperimentRecord

logger = logging.getLogger("benchlab.storage.experiments")


class ExperimentStore:
    """Thread-safe CRUD access to experiment records persisted as JSON files."""

    def __init__(self, directory: Optional[Path] = None):
        ensure_directories()
        self._dir = directory or EXPERIMENTS_DIR
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _path(self, experiment_id: str) -> Path:
        return self._dir / f"{experiment_id}.json"

    def save(self, record: ExperimentRecord) -> None:
        with self._lock:
            path = self._path(record.id)
            path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
            logger.debug("Persisted experiment %s -> %s", record.id, path)

    def get(self, experiment_id: str) -> Optional[ExperimentRecord]:
        with self._lock:
            path = self._path(experiment_id)
            if not path.exists():
                return None
            return self._load(path)

    def _load(self, path: Path) -> Optional[ExperimentRecord]:
        """Parse a record file; one saved in a shape that is no longer valid is skipped."""
        try:
            return ExperimentRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError as exc:  # pydantic's ValidationError is a ValueError
            logger.warning("Skipping experiment %s: it no longer validates (%s)", path.stem,
                           str(exc).splitlines()[0])
            return None

    def delete(self, experiment_id: str) -> bool:
        path = self._path(experiment_id)
        if path.exists():
            path.unlink()
            return True
        return False

    def list_all(self) -> list[ExperimentRecord]:
        records = [record for record in map(self._load, sorted(self._dir.glob("*.json"))) if record]
        records.sort(key=lambda r: r.created_at, reverse=True)
        return records


# Module-level singleton for convenience; safe because the store itself is
# stateless beyond the filesystem and internally locked.
from infrastructure.storage.persistence import persistence_backend, sqlite_store  # noqa: E402

experiment_store = sqlite_store() if persistence_backend() == "sqlite" else ExperimentStore()
