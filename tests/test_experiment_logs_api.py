"""A job's log is read from a path built out of the URL, so the URL must not choose the folder."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from apps.api.app.api.routes import experiments as routes
from apps.api.app.main import app

client = TestClient(app, base_url="http://localhost:8000")


@pytest.fixture
def logs(tmp_path, monkeypatch):
    root = tmp_path / "logs"
    (root / "abc123def456").mkdir(parents=True)
    (root / "abc123def456" / "job1.log").write_text("one\ntwo\nthree\n")
    (tmp_path / "secret.log").write_text("not for the dashboard\n")
    monkeypatch.setattr(routes, "LOGS_DIR", root)
    return root


def test_a_jobs_log_lines_are_returned_with_a_tail(logs):
    response = client.get("/api/v1/experiments/abc123def456/logs/job1", params={"tail": 2})

    assert response.status_code == 200
    assert response.json() == {"lines": ["two", "three"]}


def test_a_job_without_a_log_is_not_found(logs):
    assert client.get("/api/v1/experiments/abc123def456/logs/missing").status_code == 404


@pytest.mark.parametrize("path", [
    "/api/v1/experiments/%2e%2e/logs/secret",
    "/api/v1/experiments/abc123def456/logs/%2e%2e",
    "/api/v1/experiments/.hidden/logs/job1",
    "/api/v1/experiments/a%5cb/logs/job1",
])
def test_an_id_that_is_not_a_plain_name_never_reaches_the_filesystem(logs, path):
    response = client.get(path)

    assert response.status_code == 404
    assert "not for the dashboard" not in response.text
