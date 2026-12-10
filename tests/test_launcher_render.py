"""Placeholder expansion for launcher commands and environments."""

import pytest

from infrastructure.providers.launcher_render import (
    LaunchRenderError,
    model_values,
    render_command,
    render_env,
)


def test_substitutes_after_splitting_so_spaces_in_values_survive():
    argv = render_command(
        "run --model {model} --out={out}", {"model": "/Users/me/My Models/a.gguf", "out": "x y"}
    )
    assert argv == ["run", "--model", "/Users/me/My Models/a.gguf", "--out=x y"]


def test_list_values_expand_into_several_arguments_and_empty_lists_vanish():
    values = {"flags": ["--a", "1"], "none": []}
    assert render_command("run {flags} {none} end", values) == ["run", "--a", "1", "end"]


def test_unset_optional_flag_is_dropped_with_its_value():
    values = {"threads": None, "gpu_layers": 99}
    argv = render_command("llama-server --threads {threads} --n-gpu-layers {gpu_layers}", values)
    assert argv == ["llama-server", "--n-gpu-layers", "99"]


def test_unset_inline_flag_is_dropped():
    assert render_command("run --revision={rev} --x", {"rev": None}) == ["run", "--x"]


def test_unset_value_without_a_flag_is_an_error():
    with pytest.raises(LaunchRenderError, match="threads"):
        render_command("run {threads}", {"threads": None})


def test_unset_value_inside_a_larger_token_is_an_error():
    with pytest.raises(LaunchRenderError, match="threads"):
        render_command("run -v {threads}:/x", {"threads": None})


@pytest.mark.parametrize("name", ["model", "model_path", "snapshot_dir", "port", "container_name"])
def test_required_placeholders_are_never_silently_dropped(name):
    with pytest.raises(LaunchRenderError, match=name):
        render_command(f"run --flag {{{name}}}", {name: None})


def test_unknown_placeholder_names_what_is_available():
    with pytest.raises(LaunchRenderError, match="nope.*model"):
        render_command("run {nope}", {"model": "m"})


def test_braces_that_are_not_placeholders_are_kept():
    argv = render_command("run --kwargs '{\"a\": 1}' {model}", {"model": "m"})
    assert argv == ["run", "--kwargs", '{"a": 1}', "m"]


def test_empty_command_is_rejected():
    with pytest.raises(LaunchRenderError, match="empty"):
        render_command("   ", {})


def test_env_sets_literals_and_expands_placeholders():
    env = render_env({"HF_HOME": "{cache}", "MODE": "fast"}, {"cache": "/c"})
    assert env.set == {"HF_HOME": "/c", "MODE": "fast"}
    assert env.unset == []


def test_env_null_removes_the_inherited_variable():
    env = render_env({"FTMETAL_API_KEY": None}, {})
    assert env.set == {}
    assert env.unset == ["FTMETAL_API_KEY"]


def test_env_with_an_unset_placeholder_leaves_the_inherited_value_alone():
    env = render_env({"HF_TOKEN": "{hf_token}"}, {"hf_token": None})
    assert env.set == {}
    assert env.unset == []


def test_model_values_mount_the_parent_of_a_local_path():
    values = model_values("/models/qwen/model-q4.gguf")
    assert values["model_mount"] == ["-v", "/models/qwen:/models:ro"]
    assert values["container_model"] == "/models/model-q4.gguf"


def test_model_values_leave_a_hub_id_untouched():
    values = model_values("org/model")
    assert values["model_mount"] == []
    assert values["container_model"] == "org/model"
