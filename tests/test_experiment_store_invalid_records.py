"""One stored experiment that no longer validates must not break listing the others."""

from __future__ import annotations

import json

import pytest

from infrastructure.storage.experiment_store import ExperimentStore
from infrastructure.storage.schemas import ExperimentDefinition, ExperimentRecord, ProviderSpec
from infrastructure.storage.sqlite_store import SQLiteStore


def _current_record() -> ExperimentRecord:
    definition = ExperimentDefinition(
        name="current", providers=[ProviderSpec(launcher_template="ollama")], models=["m"]
    )
    return ExperimentRecord(definition=definition)


def _invalid_payload() -> str:
    payload = json.loads(_current_record().model_dump_json())
    payload["id"] = "stale"
    payload["definition"]["providers"] = [{"launcher_template": "no-such-launcher"}]
    return json.dumps(payload)


def _file_store(tmp_path) -> ExperimentStore:
    store = ExperimentStore(tmp_path / "experiments")
    (tmp_path / "experiments" / "stale.json").write_text(_invalid_payload(), encoding="utf-8")
    return store


def _sqlite_store(tmp_path) -> SQLiteStore:
    store = SQLiteStore(tmp_path / "benchlab.db")
    with store._connection:
        store._connection.execute(
            "INSERT INTO experiments(id, created_at, payload) VALUES (?, ?, ?)",
            ("stale", "2020-01-01T00:00:00", _invalid_payload()),
        )
    return store


@pytest.fixture(params=[_file_store, _sqlite_store], ids=["json", "sqlite"])
def store(request, tmp_path):
    return request.param(tmp_path)


def test_listing_skips_records_that_no_longer_validate(store):
    current = _current_record()
    store.save(current)

    assert [record.id for record in store.list_all()] == [current.id]


def test_getting_a_record_that_no_longer_validates_returns_none(store):
    assert store.get("stale") is None


def test_the_skipped_record_is_reported_in_the_log(store, caplog):
    with caplog.at_level("WARNING"):
        store.list_all()

    assert "stale" in caplog.text
