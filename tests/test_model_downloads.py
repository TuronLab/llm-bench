"""Automatic model downloads for every launcher download strategy."""

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from infrastructure.providers.launcher_templates import builtin_templates
from infrastructure.providers.model_downloads import (
    ModelDownloadError,
    PreparedModel,
    prepare_model,
    pull_ollama_model,
    run_download_command,
    select_gguf_files,
)


@pytest.fixture
def models_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("BENCHLAB_MODELS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def hub(monkeypatch):
    """A stand-in for huggingface_hub that records what would be downloaded."""
    state = SimpleNamespace(files=[], snapshots=[], singles=[], snapshot_path=None,
                            constants=SimpleNamespace(HF_HUB_ENABLE_HF_TRANSFER=False))

    def snapshot_download(**kwargs):
        state.snapshots.append(kwargs)
        return state.snapshot_path

    def hf_hub_download(**kwargs):
        state.singles.append(kwargs)
        return str(Path(kwargs["local_dir"]) / kwargs["filename"])

    module = SimpleNamespace(
        HfApi=lambda: SimpleNamespace(model_info=lambda *args, **kwargs: SimpleNamespace(
            siblings=[SimpleNamespace(rfilename=name) for name in state.files])),
        snapshot_download=snapshot_download,
        hf_hub_download=hf_hub_download,
        constants=state.constants,
    )
    monkeypatch.setitem(sys.modules, "huggingface_hub", module)
    return state


def _template(name):
    return builtin_templates()[name]


# -- Hugging Face weights ---------------------------------------------------


def _hf_transfer_available(monkeypatch, available):
    monkeypatch.setattr("importlib.util.find_spec",
                        lambda name, *args: object() if available else None)


def test_a_fast_transfer_setting_this_environment_cannot_honour_is_turned_off(models_dir, hub, monkeypatch):
    """HF_HUB_ENABLE_HF_TRANSFER=1 in the user's shell makes every download fail without hf_transfer."""
    hub.files = ["config.json", "model.safetensors"]
    hub.constants.HF_HUB_ENABLE_HF_TRANSFER = True
    _hf_transfer_available(monkeypatch, available=False)

    prepare_model(_template("vllm"), "org/model", {})

    assert hub.constants.HF_HUB_ENABLE_HF_TRANSFER is False


def test_a_fast_transfer_setting_is_kept_when_hf_transfer_is_installed(models_dir, hub, monkeypatch):
    hub.files = ["config.json", "model.safetensors"]
    hub.constants.HF_HUB_ENABLE_HF_TRANSFER = True
    _hf_transfer_available(monkeypatch, available=True)

    prepare_model(_template("vllm"), "org/model", {})

    assert hub.constants.HF_HUB_ENABLE_HF_TRANSFER is True


def test_the_gguf_download_also_turns_off_an_unusable_fast_transfer(models_dir, hub, monkeypatch):
    hub.files = ["model-Q4_K_M.gguf"]
    hub.constants.HF_HUB_ENABLE_HF_TRANSFER = True
    _hf_transfer_available(monkeypatch, available=False)

    prepare_model(_template("llamacpp"), "org/model-GGUF:Q4_K_M", {})

    assert hub.constants.HF_HUB_ENABLE_HF_TRANSFER is False


def test_prepares_selected_weights_in_the_shared_cache(models_dir, hub):
    hub.files = ["config.json", "model.safetensors", "pytorch_model.bin", "other-q4.gguf"]
    hub.snapshot_path = "/cache/snapshots/abc"
    result = prepare_model(_template("vllm"), "org/model", {"revision": "v1"})
    call = hub.snapshots[0]
    assert call["revision"] == "v1"
    assert call["cache_dir"] == str(models_dir / "huggingface" / "hub")
    assert "*.safetensors" in call["allow_patterns"]
    assert "*.bin" not in call["allow_patterns"]
    assert "*.gguf" not in call["allow_patterns"]
    assert result == PreparedModel(snapshot_dir="/cache/snapshots/abc")


def test_falls_back_to_pytorch_weights_without_safetensors(models_dir, hub):
    hub.files = ["config.json", "pytorch_model.bin"]
    prepare_model(_template("vllm"), "org/model", {})
    assert "*.bin" in hub.snapshots[0]["allow_patterns"]


def test_a_revision_in_extra_args_is_honoured(models_dir, hub):
    hub.files = ["model.safetensors"]
    prepare_model(_template("vllm"), "org/model", {"extra_args": ["--revision", "abc"]})
    assert hub.snapshots[0]["revision"] == "abc"


def test_unrecognised_weight_formats_are_left_to_the_server(models_dir, hub):
    hub.files = ["weights.npz"]
    assert prepare_model(_template("vllm"), "org/model", {}) == PreparedModel()
    assert hub.snapshots == []


def test_gguf_load_format_is_left_to_the_server(models_dir, hub):
    hub.files = ["model.safetensors"]
    result = prepare_model(_template("vllm"), "org/model", {"extra_args": ["--load-format=gguf"]})
    assert result == PreparedModel()


def test_a_local_model_directory_is_served_as_it_is(models_dir, hub, tmp_path):
    checkpoint = tmp_path / "checkpoint"
    checkpoint.mkdir()
    result = prepare_model(_template("freetoken-metal"), str(checkpoint), {})
    assert result.snapshot_dir == str(checkpoint)
    assert hub.snapshots == []


def test_prepare_model_false_skips_downloads(models_dir, hub):
    assert prepare_model(_template("vllm"), "org/model", {"prepare_model": False}) == PreparedModel()
    assert hub.snapshots == []


@pytest.mark.parametrize("name", ["ollama", "magnitude", "openai_compatible"])
def test_strategies_that_run_after_the_server_starts_prepare_nothing_first(models_dir, hub, name):
    assert prepare_model(_template(name), "org/model", {}) == PreparedModel()


# -- GGUF -------------------------------------------------------------------

SPLIT_REPO = [
    "README.md", "mmproj-F16.gguf",
    "Model-Q4_K_M.gguf", "Model-Q8_0.gguf", "Model-IQ4_NL.gguf",
    "BF16/Model-BF16-00001-of-00002.gguf", "BF16/Model-BF16-00002-of-00002.gguf",
]


@pytest.mark.parametrize("selector,expected", [
    ("Q4_K_M", ["Model-Q4_K_M.gguf"]),
    ("q4_k_m", ["Model-Q4_K_M.gguf"]),
    ("Q8_0", ["Model-Q8_0.gguf"]),
    ("Q4_NL", []),  # IQ4_NL is a different quantization
    ("BF16", ["BF16/Model-BF16-00001-of-00002.gguf", "BF16/Model-BF16-00002-of-00002.gguf"]),
    ("Model-Q8_0.gguf", ["Model-Q8_0.gguf"]),
])
def test_gguf_selector_picks_one_file_or_all_shards_of_one_quantization(selector, expected):
    if expected:
        assert select_gguf_files(SPLIT_REPO, selector) == expected
    else:
        with pytest.raises(ModelDownloadError, match="matches"):
            select_gguf_files(SPLIT_REPO, selector)


def test_gguf_without_a_selector_needs_a_single_candidate():
    assert select_gguf_files(["a.gguf", "mmproj-x.gguf", "README.md"], None) == ["a.gguf"]
    with pytest.raises(ModelDownloadError, match="org/repo:QUANT"):
        select_gguf_files(SPLIT_REPO, None)


def test_vision_projectors_are_never_selected():
    with pytest.raises(ModelDownloadError):
        select_gguf_files(["mmproj-F16.gguf"], "F16")


def test_gguf_is_downloaded_next_to_real_files_and_the_first_shard_is_served(models_dir, hub):
    hub.files = SPLIT_REPO
    result = prepare_model(_template("llamacpp"), "org/repo:BF16", {})
    target = models_dir / "gguf" / "org" / "repo"
    assert [call["filename"] for call in hub.singles] == [
        "BF16/Model-BF16-00001-of-00002.gguf", "BF16/Model-BF16-00002-of-00002.gguf"]
    assert all(call["local_dir"] == str(target) for call in hub.singles)
    assert result.model_path == str(target / "BF16/Model-BF16-00001-of-00002.gguf")


def test_gguf_can_name_the_exact_file(models_dir, hub):
    result = prepare_model(_template("llamacpp"), "org/repo/sub/Model-Q8_0.gguf", {})
    assert hub.singles[0]["repo_id"] == "org/repo"
    assert hub.singles[0]["filename"] == "sub/Model-Q8_0.gguf"
    assert result.model_path.endswith("sub/Model-Q8_0.gguf")


@pytest.mark.parametrize("reference", [
    "org/repo/../../escape.gguf",
    "org/repo/sub/../../../escape.gguf",
    "org/repo/./model.gguf",
    "org/repo//model.gguf",
    "org/../model.gguf",
])
def test_a_gguf_reference_cannot_climb_out_of_the_models_directory(models_dir, hub, reference):
    """The file name is joined to a local directory, so `..` would write outside it."""
    with pytest.raises(ModelDownloadError, match="not a valid"):
        prepare_model(_template("llamacpp"), reference, {})

    assert hub.singles == []


def test_a_file_the_hub_lists_with_a_parent_segment_is_not_downloaded(models_dir, hub):
    hub.files = ["../escape-Q4_K_M.gguf"]

    with pytest.raises(ModelDownloadError, match="outside"):
        prepare_model(_template("llamacpp"), "org/repo:Q4_K_M", {})

    assert hub.singles == []


def test_a_local_gguf_path_is_used_without_downloading(models_dir, hub, tmp_path):
    gguf = tmp_path / "m.gguf"
    gguf.write_bytes(b"x")
    assert prepare_model(_template("llamacpp"), str(gguf), {}).model_path == str(gguf)
    assert hub.singles == []


def test_a_missing_local_gguf_is_reported(models_dir, hub):
    with pytest.raises(ModelDownloadError, match="not found"):
        prepare_model(_template("llamacpp"), "/nope/m.gguf", {})


def test_an_unintelligible_gguf_reference_is_reported(models_dir, hub):
    with pytest.raises(ModelDownloadError, match="GGUF"):
        prepare_model(_template("llamacpp"), "just-a-name", {})


# -- oMLX model directory ---------------------------------------------------


def _snapshot(tmp_path, files):
    """A Hugging Face style snapshot: symlinks into a blobs directory."""
    blobs, snap = tmp_path / "blobs", tmp_path / "snapshots" / "rev"
    blobs.mkdir(parents=True), snap.mkdir(parents=True)
    for name, content in files.items():
        blob = blobs / f"blob-{name}"
        blob.write_bytes(content)
        os.symlink(blob, snap / name)
    return snap


def test_omlx_models_are_hard_linked_into_its_model_directory(models_dir, hub, tmp_path):
    hub.files = ["config.json", "model.safetensors"]
    hub.snapshot_path = str(_snapshot(tmp_path / "hf", {"config.json": b"{}", "model.safetensors": b"w" * 8}))
    result = prepare_model(_template("omlx"), "mlx-community/Foo-4bit", {})
    target = models_dir / "omlx" / "mlx-community--Foo-4bit"
    assert result.model_path == str(target)
    weights = target / "model.safetensors"
    assert weights.read_bytes() == b"w" * 8
    assert not weights.is_symlink()
    assert os.stat(weights).st_nlink >= 2  # shares storage with the Hugging Face cache


def test_two_organisations_with_the_same_repository_name_do_not_share_a_directory(models_dir, hub, tmp_path):
    hub.files = ["model.safetensors"]
    hub.snapshot_path = str(_snapshot(tmp_path / "a", {"model.safetensors": b"from-a"}))
    first = prepare_model(_template("omlx"), "alice/Chat-4bit", {})
    hub.snapshot_path = str(_snapshot(tmp_path / "b", {"model.safetensors": b"from-b"}))
    second = prepare_model(_template("omlx"), "bob/Chat-4bit", {})

    assert first.model_path != second.model_path
    assert (Path(first.model_path) / "model.safetensors").read_bytes() == b"from-a"
    assert (Path(second.model_path) / "model.safetensors").read_bytes() == b"from-b"


def test_a_local_omlx_model_must_be_a_model_directory(models_dir, hub, tmp_path):
    not_a_model = tmp_path / "notes"
    not_a_model.mkdir()
    (not_a_model / "readme.txt").write_text("hi")

    with pytest.raises(ModelDownloadError, match="config.json"):
        prepare_model(_template("omlx"), str(not_a_model), {})


def test_a_local_omlx_model_is_linked_under_its_directory_name(models_dir, hub, tmp_path):
    source = tmp_path / "my-model"
    source.mkdir()
    (source / "config.json").write_text("{}")
    (source / "model.safetensors").write_bytes(b"w")

    result = prepare_model(_template("omlx"), str(source), {})

    assert result.model_path == str(models_dir / "omlx" / "my-model")
    assert (models_dir / "omlx" / "my-model" / "config.json").exists()


def test_the_filesystem_root_is_not_a_model_directory(models_dir, hub):
    with pytest.raises(ModelDownloadError, match="oMLX"):
        prepare_model(_template("omlx"), "/", {})


def test_omlx_directory_is_refreshed_when_the_snapshot_changes(models_dir, hub, tmp_path):
    hub.files = ["model.safetensors"]
    hub.snapshot_path = str(_snapshot(tmp_path / "v1", {"model.safetensors": b"old"}))
    prepare_model(_template("omlx"), "org/Foo-4bit", {})
    hub.snapshot_path = str(_snapshot(tmp_path / "v2", {"model.safetensors": b"new!"}))
    prepare_model(_template("omlx"), "org/Foo-4bit", {})
    assert (models_dir / "omlx" / "org--Foo-4bit" / "model.safetensors").read_bytes() == b"new!"


def test_omlx_without_downloaded_weights_is_an_error(models_dir, hub):
    hub.files = ["weights.npz"]
    with pytest.raises(ModelDownloadError, match="oMLX"):
        prepare_model(_template("omlx"), "org/Foo-4bit", {})


# -- Ollama pulls -----------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('{"status":"downloading","completed":1,"total":2}\n{"status":"success"}\n', None),
        ('{"status":"downloading"}\n{"error":"disk full"}\n', "disk full"),
        ('{"status":"downloading","completed":1,"total":2}\n', "before reporting success"),
    ],
)
def test_ollama_requires_a_successfully_completed_download(monkeypatch, body, error):
    @contextmanager
    def stream(*args, **kwargs):
        yield httpx.Response(200, text=body, request=httpx.Request("POST", "http://ollama/api/pull"))

    monkeypatch.setattr(httpx, "stream", stream)
    if error:
        with pytest.raises(ModelDownloadError, match=error):
            pull_ollama_model("http://ollama", "model:tag")
    else:
        pull_ollama_model("http://ollama", "model:tag")


def test_an_ollama_pull_waits_as_long_as_the_download_timeout_between_progress_lines(monkeypatch):
    seen = {}

    @contextmanager
    def stream(*args, **kwargs):
        seen.update(kwargs)
        yield httpx.Response(200, text='{"status":"success"}\n',
                             request=httpx.Request("POST", "http://ollama/api/pull"))

    monkeypatch.setattr(httpx, "stream", stream)

    pull_ollama_model("http://ollama", "model:tag", idle_timeout=90)

    assert seen["timeout"].read == 90
    assert seen["timeout"].connect == 10


# -- generic download command -----------------------------------------------


def test_download_command_succeeds_quietly():
    run_download_command([sys.executable, "-c", "print('downloading')"], env=dict(os.environ))


def test_download_command_failure_includes_its_output():
    code = "import sys; print('no space left'); sys.exit(3)"
    with pytest.raises(ModelDownloadError, match="no space left"):
        run_download_command([sys.executable, "-c", code], env=dict(os.environ))


def test_download_command_that_is_not_installed_is_reported():
    with pytest.raises(ModelDownloadError, match="not-a-real-downloader"):
        run_download_command(["not-a-real-downloader", "x"], env=dict(os.environ))
