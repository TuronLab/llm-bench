"""``experiment download``: fetch the models of experiment files without running anything.

The downloads themselves are covered by test_model_downloads; here ``prepare_model`` is replaced
so the tests only check which models are asked for, how often, and what the command says.
"""

from __future__ import annotations

from unittest.mock import patch

from infrastructure.providers.model_downloads import PreparedModel

from typer.testing import CliRunner

from apps.cli.main import app

runner = CliRunner()
PREPARE = "apps.cli.commands.experiments.prepare_model"

TWO_LAUNCHERS = """
name: downloads
providers:
  - launcher_template: vllm_mlx
  - launcher_template: llamacpp
models:
  - name: tiny
    serve:
      vllm_mlx: mlx-community/Tiny-4bit
      llamacpp: unsloth/Tiny-GGUF:Q4_K_M
  - name: only-for-mlx
    serve:
      vllm_mlx: mlx-community/Other-4bit
load_testing:
  concurrent_users: [1]
  modes:
    - name: load
      input: hello
"""


def _write(tmp_path, text, name="experiment.yaml"):
    path = tmp_path / name
    path.write_text(text)
    return str(path)


def _asked_for(mock):
    return [(call.args[0].name, call.args[1]) for call in mock.call_args_list]


def test_every_model_of_every_launcher_is_downloaded_with_its_own_identifier(tmp_path):
    path = _write(tmp_path, TWO_LAUNCHERS)

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path])

    assert result.exit_code == 0, result.output
    assert _asked_for(prepare) == [
        ("vllm_mlx", "mlx-community/Tiny-4bit"),
        ("vllm_mlx", "mlx-community/Other-4bit"),
        ("llamacpp", "unsloth/Tiny-GGUF:Q4_K_M"),
    ]
    assert "3 ready, 0 failed, 0 left" in result.output


def test_a_model_shared_by_several_files_is_downloaded_once(tmp_path):
    first = _write(tmp_path, TWO_LAUNCHERS, "first.yaml")
    second = _write(tmp_path, TWO_LAUNCHERS.replace("name: downloads", "name: again"), "second.yaml")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", first, second])

    assert result.exit_code == 0, result.output
    assert len(_asked_for(prepare)) == 3


def test_models_that_download_once_the_server_is_up_are_left_for_the_run(tmp_path):
    path = _write(tmp_path, """
name: ollama-only
providers:
  - launcher_template: ollama
models:
  - name: tiny
    serve: {ollama: "smollm:135m"}
load_testing:
  concurrent_users: [1]
  modes: [{name: load, input: hello}]
""")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path], env={"COLUMNS": "200"})

    assert result.exit_code == 0, result.output
    prepare.assert_not_called()
    assert "ollama" in result.output and "smollm:135m" in result.output
    assert "when the server starts" in result.output


def test_a_server_that_is_already_running_has_nothing_to_download(tmp_path):
    path = _write(tmp_path, """
name: external
providers:
  - launcher_template: openai_compatible
    options: {endpoint: "http://127.0.0.1:9/v1"}
models:
  - name: tiny
    serve: {openai_compatible: tiny}
load_testing:
  concurrent_users: [1]
  modes: [{name: load, input: hello}]
""")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path])

    assert result.exit_code == 0, result.output
    prepare.assert_not_called()
    assert "Nothing to download ahead of the run" in result.output


def test_a_failed_download_is_reported_and_the_rest_still_download(tmp_path):
    path = _write(tmp_path, TWO_LAUNCHERS)

    def flaky(template, identifier, options):
        if identifier == "mlx-community/Tiny-4bit":
            raise RuntimeError("repository not found")
        return PreparedModel(snapshot_dir="/models/found")

    with patch(PREPARE, side_effect=flaky) as prepare:
        result = runner.invoke(app, ["experiment", "download", path], env={"COLUMNS": "200"})

    assert result.exit_code == 1
    assert len(_asked_for(prepare)) == 3
    assert "mlx-community/Tiny-4bit" in result.output and "repository not found" in result.output
    assert "2 ready, 1 failed" in result.output


def test_an_option_that_reads_a_missing_variable_fails_that_provider_only(tmp_path, monkeypatch):
    monkeypatch.delenv("BENCH_TEST_UNSET_VARIABLE", raising=False)
    path = _write(tmp_path, TWO_LAUNCHERS.replace(
        "  - launcher_template: llamacpp\n",
        "  - launcher_template: llamacpp\n    options: {context_length: \"${BENCH_TEST_UNSET_VARIABLE}\"}\n",
    ))

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path], env={"COLUMNS": "200"})

    assert result.exit_code == 1
    assert _asked_for(prepare) == [("vllm_mlx", "mlx-community/Tiny-4bit"), ("vllm_mlx", "mlx-community/Other-4bit")]
    assert "BENCH_TEST_UNSET_VARIABLE" in result.output


def test_an_invalid_file_is_reported_and_fails(tmp_path):
    path = _write(tmp_path, "name: broken\nproviders: [{launcher_template: not-a-launcher}]\nmodels: [x]\n")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path])

    assert result.exit_code == 1
    prepare.assert_not_called()
    assert "Invalid experiment file" in result.output


def test_two_instances_of_a_launcher_with_different_options_each_download_their_model(tmp_path):
    path = _write(tmp_path, """
name: two-revisions
providers:
  - launcher_template: vllm_mlx
    name: main
  - launcher_template: vllm_mlx
    name: pinned
    options: {revision: "abc123"}
models:
  - name: tiny
    serve: {vllm_mlx: mlx-community/Tiny-4bit}
load_testing:
  concurrent_users: [1]
  modes: [{name: load, input: hello}]
""")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path])

    assert result.exit_code == 0, result.output
    assert [call.args[2].get("revision") for call in prepare.call_args_list] == [None, "abc123"]


def test_a_model_the_server_resolves_itself_is_not_reported_as_ready(tmp_path):
    """prepare_model returns nothing for ids that are not org/repo, prepare_model: false, GGUF via vLLM..."""
    path = _write(tmp_path, TWO_LAUNCHERS)

    with patch(PREPARE, return_value=PreparedModel()):
        result = runner.invoke(app, ["experiment", "download", path], env={"COLUMNS": "200"})

    assert result.exit_code == 0, result.output
    assert "Ready" not in result.output
    assert "0 ready, 0 failed, 3 left for when the server starts" in result.output
    assert "mlx-community/Tiny-4bit" in result.output and "the server" in result.output


def test_catalogue_warnings_are_shown_and_a_skipped_model_is_not_called_nothing(tmp_path):
    path = _write(tmp_path, """
name: typo
providers:
  - launcher_template: vllm_mlx
models:
  - name: tiny
    serve: {vllmm: org/Tiny}
load_testing:
  concurrent_users: [1]
  modes: [{name: load, input: hello}]
""")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path], env={"COLUMNS": "200"})

    assert result.exit_code == 0, result.output
    prepare.assert_not_called()
    assert "Warning" in result.output and "vllmm" in result.output and "did you mean 'vllm'" in result.output


def test_an_unset_variable_is_reported_once_per_provider_and_says_where_it_is_read(tmp_path, monkeypatch):
    monkeypatch.delenv("BENCH_TEST_UNSET_VARIABLE", raising=False)
    path = _write(tmp_path, """
name: unset
providers:
  - launcher_template: vllm_mlx
    options: {hf_token: "${BENCH_TEST_UNSET_VARIABLE}"}
models:
  - name: one
    serve: {vllm_mlx: org/One}
  - name: two
    serve: {vllm_mlx: org/Two}
load_testing:
  concurrent_users: [1]
  modes: [{name: load, input: hello}]
""")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", path], env={"COLUMNS": "200"})

    assert result.exit_code == 1
    prepare.assert_not_called()
    assert result.output.count("BENCH_TEST_UNSET_VARIABLE") == 1
    assert "this shell" in result.output and "1 failed" in result.output


def test_a_malformed_file_does_not_stop_the_files_after_it(tmp_path):
    broken = _write(tmp_path, "name: [unclosed", "broken.yaml")
    good = _write(tmp_path, TWO_LAUNCHERS, "good.yaml")

    with patch(PREPARE) as prepare:
        result = runner.invoke(app, ["experiment", "download", broken, good], env={"COLUMNS": "200"})

    assert result.exit_code == 1
    assert len(_asked_for(prepare)) == 3
    assert "broken.yaml" in result.output
