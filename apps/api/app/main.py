"""
FastAPI application entrypoint for the LLM Benchmarking Framework API.

Run it on the host with `uv run --group api uvicorn apps.api.app.main:app`:
the servers under test are started by launcher commands on the same machine
(see infrastructure/launchers/).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from apps.api.app.api.routes import benchmarks, experiments, providers, results
from apps.api.app.core.config import settings
from apps.api.app.core.logging import configure_logging
from apps.api.app.core.origin_guard import OriginGuardMiddleware
from apps.api.app.services.experiment_service import recover_interrupted_experiments
from infrastructure.providers.process_runtime import stop_all
from infrastructure.storage.paths import ensure_directories

configure_logging()
ensure_directories()
recover_interrupted_experiments()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    # Stop every server a launcher started. `atexit` alone is not enough: on
    # SIGTERM uvicorn re-raises the signal after shutting down, and the process
    # then dies without running exit handlers, leaving the servers orphaned.
    await asyncio.to_thread(stop_all)


def _version() -> str:
    """Version of the installed package, so the API docs never go stale."""
    try:
        return version("llm-benchmarking-framework")
    except PackageNotFoundError:
        return "0.0.0"


app = FastAPI(
    lifespan=lifespan,
    title=settings.APP_NAME,
    version=_version(),
    description=(
        "REST API for orchestrating LLM benchmarks and load tests on inference servers "
        "launched from YAML templates, using lm-evaluation-harness."
    ),
)

# The API can start local processes (the command of a launcher template), so it answers
# only to the dashboard's origins, never to credentials, and only under local
# host names: a web page cannot call it, and DNS rebinding does not get through.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.ALLOWED_HOSTS)
app.add_middleware(OriginGuardMiddleware, allowed_origins=settings.CORS_ORIGINS)

app.include_router(providers.router, prefix=settings.API_V1_PREFIX)
app.include_router(benchmarks.router, prefix=settings.API_V1_PREFIX)
app.include_router(experiments.router, prefix=settings.API_V1_PREFIX)
app.include_router(results.router, prefix=settings.API_V1_PREFIX)


@app.get("/health", tags=["health"])
def health() -> dict:
    return {"status": "ok"}
