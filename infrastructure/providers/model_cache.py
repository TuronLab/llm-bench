"""Shared model cache paths and Hugging Face download preparation."""

from __future__ import annotations

import logging
import os
import socket
from pathlib import Path

logger = logging.getLogger("benchlab.providers.model_cache")

HF_PROVIDER_TYPES = {"vllm", "freetoken", "huggingface", "mlx_lm", "vllm_mlx", "freetoken-metal"}


def local_models_dir() -> Path:
    return Path(os.environ.get("BENCHLAB_MODELS_DIR", Path(__file__).resolve().parents[2] / "models"))


def host_models_dir() -> Path | None:
    configured = os.environ.get("BENCHLAB_HOST_MODELS_DIR")
    if configured:
        return Path(configured)
    if Path("/.dockerenv").exists():
        try:
            import docker

            client = docker.from_env()
            try:
                container = client.containers.get(socket.gethostname())
                for mount in container.attrs.get("Mounts", []):
                    if mount.get("Destination") == str(local_models_dir()) and mount.get("Type") == "bind":
                        return Path(mount["Source"])
            finally:
                client.close()
        except Exception as exc:  # noqa: BLE001 - shared mount is optional outside Compose
            logger.info("Could not discover host model directory: %s", exc)
        return None
    return local_models_dir().resolve()


def huggingface_cache_dir() -> Path:
    return local_models_dir() / "huggingface"


def prepare_huggingface_model(provider_type: str, model: str, options: dict) -> bool:
    """Download HF weights into the shared cache before starting an inference server.

    Returns False for external servers, paths, and models whose custom cache is
    not visible through the backend's shared mount.
    """
    if provider_type not in HF_PROVIDER_TYPES or (provider_type == "freetoken" and options.get("manage") is False):
        return False
    if options.get("prepare_model") is False:
        return False
    if model.startswith(("/", ".", "~")) or Path(model).exists() or model.count("/") > 1:
        return False
    host_root = host_models_dir()
    if host_root is None:
        logger.info("Shared host model directory is unavailable; %s will prepare %s itself", provider_type, model)
        return False
    custom_cache = options.get("host_models_dir")
    if custom_cache and Path(custom_cache) != host_root / "huggingface":
        logger.info("Using provider-specific cache; %s will prepare %s itself", provider_type, model)
        return False
    if provider_type in {"mlx_lm", "vllm_mlx", "freetoken-metal"}:
        import httpx
        from urllib.parse import urlsplit

        token = os.environ.get("BENCHLAB_MLX_AGENT_TOKEN", "")
        default_host = "host.docker.internal" if Path("/.dockerenv").exists() else "127.0.0.1"
        agent_url = str(options.get("agent_url") or os.environ.get(
            "BENCHLAB_MLX_AGENT_URL", f"http://{default_host}:8877"
        )).rstrip("/")
        if urlsplit(agent_url).hostname not in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}:
            logger.info("Agent is remote; %s will prepare %s itself", provider_type, model)
            return False
        try:
            response = httpx.get(f"{agent_url}/info", headers={"Authorization": f"Bearer {token}"}, timeout=5)
            response.raise_for_status()
            agent_cache = Path(response.json()["hf_hub_cache"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Cannot inspect agent cache; %s will prepare %s itself: %s", provider_type, model, exc)
            return False
        if agent_cache != host_root / "huggingface" / "hub":
            logger.info("Agent uses a different cache; %s will prepare %s itself", provider_type, model)
            return False

    # Download metadata first, then choose one weight format. Repositories often
    # contain multiple full-size copies or GGUF quantizations of the same model.
    from huggingface_hub import HfApi, snapshot_download

    revision = options.get("revision") if provider_type in {"huggingface", "vllm"} else None
    extra = options.get("extra_args", [])
    if isinstance(extra, list):
        for index, arg in enumerate(extra):
            if arg == "--revision" and index + 1 < len(extra):
                revision = extra[index + 1]
            elif isinstance(arg, str) and arg.startswith("--revision="):
                revision = arg.split("=", 1)[1]
    token = options.get("hf_token") or None
    info = HfApi().model_info(model, revision=revision, token=token, files_metadata=False)
    filenames = [item.rfilename for item in info.siblings or []]
    load_format = None
    if provider_type == "vllm" and isinstance(extra, list):
        for index, arg in enumerate(extra):
            if arg == "--load-format" and index + 1 < len(extra):
                load_format = extra[index + 1]
            elif isinstance(arg, str) and arg.startswith("--load-format="):
                load_format = arg.split("=", 1)[1]
    if load_format == "gguf":
        logger.info("GGUF model %s is managed by the provider", model)
        return False
    patterns = ["*.json", "*.py", "*.model", "*.tiktoken", "*.txt", "*.jsonl", "*.jinja",
                "*.vocab", "*.merges"]
    if load_format not in {"pt", "npcache"} and any(name.endswith(".safetensors") for name in filenames):
        patterns.append("*.safetensors")
    elif any(name.endswith((".bin", ".pt", ".pth")) for name in filenames):
        patterns.extend(["*.bin", "*.pt", "*.pth"])
    else:
        logger.info("Unrecognized weight format for %s; the provider will prepare it", model)
        return False
    (huggingface_cache_dir() / "hub").mkdir(parents=True, exist_ok=True)
    logger.info("Preparing Hugging Face model %s in %s", model, huggingface_cache_dir())
    snapshot_download(repo_id=model, revision=revision, token=token,
                      cache_dir=str(huggingface_cache_dir() / "hub"), allow_patterns=patterns)
    logger.info("Hugging Face model %s is downloaded", model)
    return True
