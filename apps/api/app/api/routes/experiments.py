from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Query

from apps.api.app.services import experiment_service
from infrastructure.storage.paths import LOGS_DIR
from infrastructure.storage.schemas import ExperimentDefinition

router = APIRouter(prefix="/experiments", tags=["experiments"])


@router.get("")
def list_experiments():
    return {"experiments": [r.summary() for r in experiment_service.list_experiments()]}


@router.post("", status_code=201)
def create_experiment(definition: ExperimentDefinition, overwrite: bool = Query(False)):
    problems = experiment_service.option_problems(definition)
    if problems:
        raise HTTPException(status_code=422, detail=" ".join(problems))
    record = experiment_service.create_experiment(definition, overwrite=overwrite)
    response = record.model_dump(mode="json")
    response["skipped_items"] = record.__dict__.get("skipped_items", [])
    response["warnings"] = record.definition.warnings()
    return response


@router.get("/{experiment_id}")
def get_experiment(experiment_id: str):
    record = experiment_service.get_experiment(experiment_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Experiment '{experiment_id}' not found")
    response = record.model_dump(mode="json")
    response["warnings"] = record.definition.warnings()
    return response


@router.post("/{experiment_id}/run")
def run_experiment(experiment_id: str):
    record = experiment_service.get_experiment(experiment_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Experiment '{experiment_id}' not found")
    experiment_service.run_experiment_background(experiment_id)
    return {"status": "started", "experiment_id": experiment_id}


@router.post("/{experiment_id}/cancel")
def cancel_experiment(experiment_id: str):
    cancelled = experiment_service.cancel_experiment(experiment_id)
    if not cancelled:
        raise HTTPException(
            status_code=409,
            detail="Experiment is not currently running or does not exist",
        )
    return {"status": "cancelled", "experiment_id": experiment_id}


# Ids are generated hex strings. The log path is built from them, so anything
# that is not a plain name (``..``, a dotfile, a backslash) must not reach the disk.
_PLAIN_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


@router.get("/{experiment_id}/logs/{job_id}")
def get_job_logs(experiment_id: str, job_id: str, tail: int = 500):
    log_path = LOGS_DIR / experiment_id / f"{job_id}.log"
    if not (_PLAIN_ID.fullmatch(experiment_id) and _PLAIN_ID.fullmatch(job_id)) or not log_path.exists():
        raise HTTPException(status_code=404, detail="No logs found for this job yet")
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"lines": lines[-tail:]}
