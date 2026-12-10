"""Automatic model downloads, one strategy per launcher template.

Models live under one shared directory (``BENCHLAB_MODELS_DIR``, default
``./models``) so several launchers reuse the same files:

``huggingface``
    Weights go to ``<models>/huggingface/hub``, the cache vLLM, mlx-lm,
    FreeToken and Transformers all read. One weight format is chosen
    (safetensors, else PyTorch) because repositories often hold several
    full-size copies.
``gguf``
    One GGUF file (or all its shards) goes to ``<models>/gguf/<org>/<repo>``
    as real files, so it can also be mounted into a container.
``omlx``
    The Hugging Face download is hard-linked into ``<models>/omlx/<name>``,
    the layout oMLX scans, without storing the weights twice.
``ollama`` and ``command``
    Run against the server once it is up (see ``pull_ollama_model`` and
    ``run_download_command``).

Everything here is idempotent: a model that is already complete is not
downloaded again.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Mapping, Optional, Sequence

import httpx

from infrastructure.providers.launcher_templates import LauncherTemplate

logger = logging.getLogger("benchlab.providers.downloads")

# Strategies that complete before the server starts.
PRE_START_STRATEGIES = ("huggingface", "gguf", "omlx")

_METADATA_PATTERNS = ["*.json", "*.py", "*.model", "*.tiktoken", "*.txt", "*.jsonl", "*.jinja",
                      "*.vocab", "*.merges"]
_SHARD = re.compile(r"^(?P<stem>.+)-\d{5}-of-\d{5}\.gguf$", re.IGNORECASE)


class ModelDownloadError(RuntimeError):
    """A model could not be downloaded or located."""


@dataclasses.dataclass(frozen=True)
class PreparedModel:
    """Where a downloaded model is, for launchers whose command needs a path."""

    model_path: Optional[str] = None
    snapshot_dir: Optional[str] = None


def local_models_dir() -> Path:
    return Path(os.environ.get("BENCHLAB_MODELS_DIR", Path(__file__).resolve().parents[2] / "models"))


def huggingface_cache_dir() -> Path:
    return local_models_dir() / "huggingface"


def _is_local_path(model: str) -> bool:
    return model.startswith(("/", ".", "~")) or Path(model).exists()


def prepare_model(template: LauncherTemplate, model: str, options: Mapping) -> PreparedModel:
    """Download ``model`` ahead of the server when the template's strategy works that way."""
    if template.download not in PRE_START_STRATEGIES:
        return PreparedModel()
    if options.get("prepare_model") is False and not (
        template.download == "gguf" and _is_local_path(model)
    ):
        return PreparedModel()
    if template.download == "huggingface":
        return _prepare_huggingface(model, options)
    if template.download == "gguf":
        return _prepare_gguf(model, options)
    return _prepare_omlx(model, options)


# -- Hugging Face -----------------------------------------------------------


def _option_flag(extra_args: Sequence, flag: str) -> Optional[str]:
    """Value of ``--flag value`` or ``--flag=value`` in a server's extra arguments."""
    for index, arg in enumerate(extra_args):
        if arg == flag and index + 1 < len(extra_args):
            return str(extra_args[index + 1])
        if isinstance(arg, str) and arg.startswith(f"{flag}="):
            return arg.split("=", 1)[1]
    return None


def _huggingface_hub():
    """``huggingface_hub``, with a fast-transfer setting this environment cannot honour switched off.

    The API now runs in your own shell, so ``HF_HUB_ENABLE_HF_TRANSFER=1`` (a common
    line in a profile) reaches it even when ``hf_transfer`` is not installed in
    its environment, and every download would then fail with an opaque error.
    """
    import huggingface_hub

    try:
        from huggingface_hub import constants  # a lazily loaded submodule, so not a plain getattr
    except ImportError:
        constants = None
    if (getattr(constants, "HF_HUB_ENABLE_HF_TRANSFER", False)
            and importlib.util.find_spec("hf_transfer") is None):
        logger.warning("HF_HUB_ENABLE_HF_TRANSFER is set but hf_transfer is not installed here; "
                       "downloading without it")
        constants.HF_HUB_ENABLE_HF_TRANSFER = False
    return huggingface_hub


def _prepare_huggingface(model: str, options: Mapping) -> PreparedModel:
    if _is_local_path(model):
        path = Path(model).expanduser()
        return PreparedModel(snapshot_dir=str(path) if path.exists() else None)
    if model.count("/") != 1:
        return PreparedModel()  # not a plain repository id; the server resolves it
    hub = _huggingface_hub()
    HfApi, snapshot_download = hub.HfApi, hub.snapshot_download

    extra = options.get("extra_args", [])
    revision = options.get("revision") or _option_flag(extra, "--revision")
    token = options.get("hf_token") or None
    if _option_flag(extra, "--load-format") == "gguf":
        logger.info("GGUF model %s is managed by the server", model)
        return PreparedModel()
    info = HfApi().model_info(model, revision=revision, token=token, files_metadata=False)
    names = [item.rfilename for item in info.siblings or []]
    patterns = list(_METADATA_PATTERNS)
    if _option_flag(extra, "--load-format") not in {"pt", "npcache"} and any(
        name.endswith(".safetensors") for name in names
    ):
        patterns.append("*.safetensors")
    elif any(name.endswith((".bin", ".pt", ".pth")) for name in names):
        patterns.extend(["*.bin", "*.pt", "*.pth"])
    else:
        logger.info("Unrecognized weight format for %s; the server will prepare it", model)
        return PreparedModel()
    hub = huggingface_cache_dir() / "hub"
    hub.mkdir(parents=True, exist_ok=True)
    logger.info("Preparing Hugging Face model %s in %s", model, hub)
    snapshot = snapshot_download(repo_id=model, revision=revision, token=token,
                                 cache_dir=str(hub), allow_patterns=patterns)
    logger.info("Hugging Face model %s is downloaded", model)
    return PreparedModel(snapshot_dir=str(snapshot) if snapshot else None)


# -- GGUF -------------------------------------------------------------------


def select_gguf_files(filenames: Sequence[str], selector: Optional[str]) -> list[str]:
    """The files of the single GGUF model that ``selector`` (a quantization or filename) names.

    Vision projectors are never chosen. All shards of a split model are
    returned, in order; anything else that matches more than one model is
    ambiguous and rejected.
    """
    candidates = [name for name in filenames
                  if name.lower().endswith(".gguf") and "mmproj" not in name.lower()]
    if selector:
        # A quantization is a whole token: Q4_NL must not match IQ4_NL.
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(selector)}(?![A-Za-z0-9])", re.IGNORECASE)
        candidates = [name for name in candidates if pattern.search(name)]
    groups: dict[str, list[str]] = {}
    for name in candidates:
        shard = _SHARD.match(name)
        groups.setdefault(shard.group("stem") if shard else name, []).append(name)
    if not groups:
        raise ModelDownloadError(
            f"No GGUF file matches '{selector}'. Files in the repository: {', '.join(filenames) or 'none'}"
        )
    if len(groups) > 1:
        raise ModelDownloadError(
            "Several GGUF models match; name one with org/repo:QUANT (a quantization such as Q4_K_M) "
            f"or org/repo/file.gguf. Candidates: {', '.join(sorted(groups))}"
        )
    return sorted(next(iter(groups.values())))


def _split_gguf_reference(model: str) -> tuple[str, Optional[str], Optional[str]]:
    """``(repo, selector, exact_file)`` for org/repo[:QUANT] or org/repo/path/file.gguf."""
    parts = model.split("/")
    if model.lower().endswith(".gguf") and len(parts) >= 3:
        if any(part in ("", ".", "..") for part in parts):
            raise ModelDownloadError(
                f"'{model}' is not a valid GGUF reference: it has an empty, '.' or '..' path segment"
            )
        return "/".join(parts[:2]), None, "/".join(parts[2:])
    repo, _, selector = model.partition(":")
    if repo.count("/") == 1 and all(repo.split("/")):
        return repo, selector or None, None
    raise ModelDownloadError(
        f"Cannot interpret '{model}' as a GGUF model: use an absolute path, org/repo:QUANT "
        "or org/repo/file.gguf"
    )


def _prepare_gguf(model: str, options: Mapping) -> PreparedModel:
    if _is_local_path(model):
        path = Path(model).expanduser()
        if not path.exists():
            raise ModelDownloadError(f"GGUF model not found: {path}")
        return PreparedModel(model_path=str(path))
    hub = _huggingface_hub()
    HfApi, hf_hub_download = hub.HfApi, hub.hf_hub_download

    repo, selector, exact = _split_gguf_reference(model)
    token = options.get("hf_token") or None
    revision = options.get("revision") or None
    if exact:
        files = [exact]
    else:
        info = HfApi().model_info(repo, revision=revision, token=token, files_metadata=False)
        files = select_gguf_files([item.rfilename for item in info.siblings or []], selector)
    target = local_models_dir() / "gguf" / repo
    target.mkdir(parents=True, exist_ok=True)
    for filename in files:
        _require_inside(target, filename)
    paths = []
    for filename in files:
        logger.info("Preparing GGUF file %s from %s", filename, repo)
        paths.append(hf_hub_download(repo_id=repo, filename=filename, revision=revision,
                                     token=token, local_dir=str(target)))
    return PreparedModel(model_path=str(paths[0]))


def _require_inside(directory: Path, filename: str) -> None:
    """Refuse a file name that would be written outside ``directory``."""
    root = directory.resolve()
    if not (root / filename).resolve().is_relative_to(root):
        raise ModelDownloadError(f"Refusing to download '{filename}': it would be written outside {directory}")


# -- oMLX -------------------------------------------------------------------


def _link_file(source: Path, destination: Path) -> None:
    if destination.exists() and os.path.samefile(source, destination):
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    try:
        os.link(source, destination)
    except OSError:  # another filesystem: fall back to a copy
        shutil.copy2(source, destination)


def _omlx_directory_name(model: str) -> str:
    """The directory (and so the served id) a model gets under oMLX's model directory.

    A repository id keeps its organisation (``org--repo``, as the Hugging Face
    cache does) so two organisations' models of the same name stay apart; a
    local directory keeps its own name.
    """
    if _is_local_path(model):
        name = Path(model).expanduser().resolve().name
        if not name:
            raise ModelDownloadError(f"oMLX cannot serve '{model}': it is not a model directory")
        return name
    return model.strip("/").replace("/", "--")


def _prepare_omlx(model: str, options: Mapping) -> PreparedModel:
    name = _omlx_directory_name(model)
    if _is_local_path(model) and not (Path(model).expanduser() / "config.json").is_file():
        raise ModelDownloadError(
            f"oMLX needs a model directory, but {model} has no config.json: "
            "point it at the directory of an MLX-format model"
        )
    prepared = _prepare_huggingface(model, options)
    if not prepared.snapshot_dir:
        raise ModelDownloadError(
            f"oMLX needs the weights of '{model}' in a local directory, but none could be downloaded: "
            "use an MLX-format Hugging Face repository (safetensors) or a local directory"
        )
    snapshot = Path(prepared.snapshot_dir)
    target = local_models_dir() / "omlx" / name
    for source in sorted(path for path in snapshot.rglob("*") if path.is_file()):
        _link_file(source.resolve(), target / source.relative_to(snapshot))
    return PreparedModel(model_path=str(target), snapshot_dir=prepared.snapshot_dir)


# -- after the server is up -------------------------------------------------


def pull_ollama_model(server_url: str, model: str, idle_timeout: Optional[float] = None) -> None:
    """Pull ``model`` through a running Ollama server, logging progress.

    The pull is a stream of progress lines: it fails when the server stays silent
    for ``idle_timeout`` seconds (never, when ``None``), however long the whole
    download takes.
    """
    logger.info("Pulling Ollama model %s", model)
    last_percent, finished = -1, False
    with httpx.stream("POST", f"{server_url.rstrip('/')}/api/pull", json={"name": model},
                      timeout=httpx.Timeout(10.0, read=idle_timeout)) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if not line:
                continue
            event = json.loads(line)
            if event.get("error"):
                raise ModelDownloadError(f"Ollama could not download {model}: {event['error']}")
            status = event.get("status", "unknown")
            finished = finished or status == "success"
            completed, total = event.get("completed"), event.get("total")
            if completed is not None and total:
                percent = completed * 100 / total
                if int(percent) <= last_percent:
                    continue
                last_percent = int(percent)
                logger.info("Ollama model %s: %s (%.1f%%)", model, status, percent)
            else:
                logger.info("Ollama model %s: %s", model, status)
    if not finished:
        raise ModelDownloadError(f"Ollama download for {model} ended before reporting success")
    logger.info("Finished pulling Ollama model %s", model)


def run_download_command(argv: Sequence[str], env: Mapping[str, str],
                         timeout: Optional[float] = None) -> None:
    """Run a template's download command, logging its output; a failure keeps the last lines."""
    try:
        process = subprocess.Popen(list(argv), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, text=True, env=dict(env))
    except OSError as exc:
        raise ModelDownloadError(f"Could not run '{argv[0]}': {exc}") from exc
    watchdog = threading.Timer(timeout, process.kill) if timeout else None
    if watchdog:
        watchdog.start()
    tail: list[str] = []
    try:
        for line in process.stdout:
            line = line.rstrip()
            logger.info("%s: %s", argv[0], line)
            tail = (tail + [line])[-30:]
        returncode = process.wait()
    finally:
        if watchdog:
            watchdog.cancel()
    if returncode != 0:
        raise ModelDownloadError(f"{argv[0]} exited with code {returncode}:\n" + "\n".join(tail))
