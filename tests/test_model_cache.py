import sys
from types import SimpleNamespace

from infrastructure.providers.model_cache import prepare_huggingface_model


def test_prepares_selected_huggingface_weights_in_shared_cache(monkeypatch, tmp_path):
    downloads = []
    info = SimpleNamespace(siblings=[SimpleNamespace(rfilename=name) for name in [
        "config.json", "model.safetensors", "pytorch_model.bin", "other-q4.gguf"
    ]])
    hub = SimpleNamespace(
        HfApi=lambda: SimpleNamespace(model_info=lambda *args, **kwargs: info),
        snapshot_download=lambda **kwargs: downloads.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setenv("BENCHLAB_MODELS_DIR", str(tmp_path))
    monkeypatch.setenv("BENCHLAB_HOST_MODELS_DIR", str(tmp_path))

    assert prepare_huggingface_model("vllm", "org/model", {"revision": "v1"})
    assert downloads[0]["revision"] == "v1"
    assert downloads[0]["cache_dir"] == str(tmp_path / "huggingface" / "hub")
    assert "*.safetensors" in downloads[0]["allow_patterns"]
    assert "*.bin" not in downloads[0]["allow_patterns"]
    assert "*.gguf" not in downloads[0]["allow_patterns"]


def test_does_not_download_external_or_local_models(monkeypatch, tmp_path):
    monkeypatch.setenv("BENCHLAB_MODELS_DIR", str(tmp_path))
    monkeypatch.setenv("BENCHLAB_HOST_MODELS_DIR", str(tmp_path))
    assert not prepare_huggingface_model("openai_compatible", "org/model", {})
    assert not prepare_huggingface_model("freetoken", "org/model", {"manage": False})
    assert not prepare_huggingface_model("vllm", "/some/local/model", {})
    assert not prepare_huggingface_model("vllm", "org/model", {"prepare_model": False})


def test_freetoken_metal_downloads_only_into_cache_shared_with_agent(monkeypatch, tmp_path):
    import httpx

    downloads = []
    info = SimpleNamespace(siblings=[SimpleNamespace(rfilename=name) for name in [
        "config.json", "model.safetensors"
    ]])
    hub = SimpleNamespace(
        HfApi=lambda: SimpleNamespace(model_info=lambda *args, **kwargs: info),
        snapshot_download=lambda **kwargs: downloads.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setenv("BENCHLAB_MODELS_DIR", str(tmp_path))
    monkeypatch.setenv("BENCHLAB_HOST_MODELS_DIR", str(tmp_path))
    agent_cache = {"value": str(tmp_path / "huggingface" / "hub")}
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"hf_hub_cache": agent_cache["value"]}))

    assert prepare_huggingface_model("freetoken-metal", "org/model", {})
    assert downloads[0]["cache_dir"] == agent_cache["value"]
    agent_cache["value"] = str(tmp_path / "elsewhere")
    assert not prepare_huggingface_model("freetoken-metal", "org/model", {})
    assert len(downloads) == 1
