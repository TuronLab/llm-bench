"""API application configuration, sourced from environment variables.

The API starts local server processes, so by default only the dashboard's own
origins and the local host names are accepted; widen them explicitly with
``BENCHLAB_CORS_ORIGINS`` and ``BENCHLAB_ALLOWED_HOSTS`` (``*`` allows any).
"""

from __future__ import annotations

import os

DEFAULT_CORS_ORIGINS = (
    "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173"
)
DEFAULT_ALLOWED_HOSTS = "localhost,127.0.0.1"


def parse_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings:
    APP_NAME: str = "LLM Benchmarking Framework API"
    API_V1_PREFIX: str = "/api/v1"
    CORS_ORIGINS: list[str] = parse_list(os.environ.get("BENCHLAB_CORS_ORIGINS", DEFAULT_CORS_ORIGINS))
    ALLOWED_HOSTS: list[str] = parse_list(os.environ.get("BENCHLAB_ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS))
    LOG_LEVEL: str = os.environ.get("BENCHLAB_LOG_LEVEL", "INFO")


settings = Settings()
