"""The command-line client: a thin layer over the API, so the API is replaced by canned answers."""

from __future__ import annotations

import shlex
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from apps.cli.commands import experiments as experiment_commands
from apps.cli.main import app

runner = CliRunner()
EXAMPLES = Path(__file__).resolve().parents[1] / "experiments" / "examples"
CLIENT = "apps.cli.client.client"

PROVIDERS = {
    "types": ["vllm", "vllm-docker", "openai_compatible"],
    "schemas": {
        "vllm": [
            {"key": "tensor_parallel_size", "label": "Tensor parallel size", "type": "integer", "default": 1},
            {"key": "gpu_memory_utilization", "label": "GPU memory", "type": "number", "default": 0.9},
            {"key": "trust_remote_code", "label": "Trust remote code", "type": "boolean", "default": False},
        ],
    },
    "templates": {
        "vllm": {"kind": "server", "runs_in_docker": False, "requires": ["vllm"]},
        "vllm-docker": {"kind": "server", "runs_in_docker": True, "requires": ["docker"]},
        "openai_compatible": {"kind": "external", "runs_in_docker": False, "requires": []},
    },
}


def test_the_providers_table_says_where_each_template_runs():
    with patch(f"{CLIENT}.get", return_value=PROVIDERS):
        result = runner.invoke(app, ["providers", "list"])

    assert result.exit_code == 0
    for expected in ("vllm-docker", "docker", "local", "already running", "tensor_parallel_size"):
        assert expected in result.output


def test_a_valid_experiment_reports_how_many_jobs_it_will_run():
    result = runner.invoke(app, ["experiment", "validate", str(EXAMPLES / "quickstart.yaml")])

    assert result.exit_code == 0
    assert "Valid" in result.output
    assert "jobs" in result.output


def test_a_launcher_without_an_identifier_for_a_model_is_not_counted_as_a_job():
    """catalogue.yaml names smollm-135m for two of its six launchers only."""
    result = runner.invoke(app, ["experiment", "validate", str(EXAMPLES / "catalogue.yaml")])

    assert result.exit_code == 0
    assert "8 provider/model pairs" in result.output  # 6 for qwen3-8b + 2 for smollm-135m


def test_the_job_table_says_which_provider_ran_each_job():
    record = {
        "definition": {"name": "demo"},
        "status": "completed",
        "jobs": [
            {"provider_name": "vllm", "model": "qwen", "benchmark": "load_testing:load:1", "status": "completed"},
            {"provider_name": "omlx", "model": "qwen", "benchmark": "load_testing:load:1", "status": "failed",
             "error": "omlx is not installed"},
        ],
    }
    with patch(f"{CLIENT}.get", return_value=record):
        result = runner.invoke(app, ["experiment", "status", "abc"], env={"COLUMNS": "140"})

    assert result.exit_code == 0
    assert "Provider" in result.output
    rows = [line for line in result.output.splitlines() if "qwen" in line]
    assert any("vllm" in row for row in rows) and any("omlx" in row for row in rows)


TYPO_EXPERIMENT = """
name: typo
providers:
  - launcher_template: vllm
models:
  - name: qwen
    serve: {vlmm: org/qwen}
  - plain
benchmarks: [gsm8k]
"""


def _finished(jobs, status="completed", warnings=()):
    return {"id": "abc123", "status": status, "definition": {"name": "demo"}, "jobs": jobs,
            "warnings": list(warnings)}


def _job(provider, model, benchmark, status, error=None):
    return {"id": f"{provider}-{model}-{benchmark}", "provider_name": provider, "model": model,
            "benchmark": benchmark, "status": status, "error": error}


def test_validating_a_file_with_a_mistyped_launcher_warns_instead_of_failing(tmp_path):
    path = tmp_path / "typo.yaml"
    path.write_text(TYPO_EXPERIMENT)

    result = runner.invoke(app, ["experiment", "validate", str(path)])

    assert result.exit_code == 0
    assert "Valid" in result.output
    assert "Warning" in result.output and "vlmm" in result.output and "did you mean 'vllm'" in result.output


def test_running_a_file_shows_the_warnings_and_repeats_them_with_the_failures_at_the_end(tmp_path):
    path = tmp_path / "my typo.yaml"
    path.write_text(TYPO_EXPERIMENT)
    created = {"id": "abc123", "skipped_items": [], "warnings": ["Model 'qwen': 'vlmm' is not a launcher."],
               "jobs": [_job("vllm", "plain", "gsm8k", "pending")]}
    final = _finished([
        _job("vllm", "plain", "gsm8k", "failed", "vllm was not found in PATH [install it]"),
        _job("vllm", "plain", "mmlu", "completed"),
    ], warnings=["Model 'qwen': 'vlmm' is not a launcher."])
    with patch(f"{CLIENT}.post", side_effect=[created, {"status": "started"}]), \
         patch(f"{CLIENT}.get", return_value=final):
        result = runner.invoke(app, ["experiment", "run", str(path)], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    assert result.output.index("vlmm") < result.output.index("Started experiment")
    summary = result.output[result.output.index("Experiment finished"):]
    assert "vlmm" in summary  # the warning is repeated once the run is over
    assert "Did not complete (1)" in summary
    assert "vllm / plain / gsm8k: failed: vllm was not found in PATH [install it]" in summary
    assert f"experiment run {shlex.quote(str(path))}" in summary
    assert "mmlu" not in summary.split("Did not complete (1)")[1]


def test_a_run_with_nothing_to_run_says_so_and_does_not_start_anything(tmp_path):
    path = tmp_path / "typo.yaml"
    path.write_text(TYPO_EXPERIMENT)
    created = {"id": "abc123", "skipped_items": [], "jobs": [], "warnings": ["Model 'qwen' will not run."]}
    with patch(f"{CLIENT}.post", return_value=created) as post:
        result = runner.invoke(app, ["experiment", "run", str(path)])

    assert result.exit_code == 1  # nothing could run because of mistakes in the file
    assert "Nothing to run" in result.output and "will not run" in result.output
    assert post.call_count == 1  # created, never started


def _run_creating(tmp_path, created):
    path = tmp_path / "e.yaml"
    path.write_text(TYPO_EXPERIMENT)
    with patch(f"{CLIENT}.post", return_value=created) as post:
        result = runner.invoke(app, ["experiment", "run", str(path)])
    return result, post


def test_nothing_to_run_because_it_all_completed_before_is_not_an_error(tmp_path):
    skipped = [{"benchmark": "gsm8k", "concurrent_users": None, "provider": "vllm", "model": "plain",
                "existing_experiment_id": "old1", "existing_experiment": {"providers": ["x"]}}]

    result, post = _run_creating(tmp_path, {"id": "abc123", "jobs": [], "skipped_items": skipped, "warnings": []})

    assert result.exit_code == 0
    assert "Nothing to run" in result.output and "already completed" in result.output
    assert post.call_count == 1


def test_nothing_to_run_because_of_mistakes_fails_the_command(tmp_path):
    result, _ = _run_creating(tmp_path, {"id": "abc123", "jobs": [], "skipped_items": [],
                                         "warnings": ["Model 'qwen' will not run."]})

    assert result.exit_code == 1
    assert "see the warnings above" in result.output


def test_a_file_that_defines_no_work_says_so(tmp_path):
    result, _ = _run_creating(tmp_path, {"id": "abc123", "jobs": [], "skipped_items": [], "warnings": []})

    assert result.exit_code == 1
    assert "defines no benchmarks or load test" in result.output


def test_names_that_look_like_rich_markup_are_printed_as_they_are(tmp_path):
    path = tmp_path / "e.yaml"
    path.write_text(TYPO_EXPERIMENT)
    created = {"id": "abc123", "skipped_items": [], "warnings": [], "jobs": [_job("p[x]", "a[/v2]", "b[bold]", "pending")]}
    final = _finished([_job("p[x]", "a[/v2]", "b[bold]", "failed", "boom [/oops]")])
    with patch(f"{CLIENT}.post", side_effect=[created, {"status": "started"}]), \
         patch(f"{CLIENT}.get", return_value=final):
        result = runner.invoke(app, ["experiment", "run", str(path)], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    assert result.output.count("a[/v2]") >= 2 and "p[x]" in result.output and "b[bold]" in result.output


def test_the_details_of_an_invalid_file_are_not_swallowed_as_markup(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text('name: bad\nproviders: [{launcher_template: vllm}]\nmodels: [m]\nbenchmarks: ["[red]x"]\n')

    result = runner.invoke(app, ["experiment", "validate", str(path)], env={"COLUMNS": "200"})

    assert result.exit_code == 1
    assert "[red]x" in result.output


def test_the_status_of_an_experiment_repeats_its_warnings():
    record = _finished([_job("vllm", "qwen", "gsm8k", "completed")], warnings=["Model 'qwen' is skipped by omlx."])
    with patch(f"{CLIENT}.get", return_value=record):
        result = runner.invoke(app, ["experiment", "status", "abc123"], env={"COLUMNS": "200"})

    assert "Warning: Model 'qwen' is skipped by omlx." in result.output


def test_a_clean_run_has_no_failure_summary(tmp_path):
    path = tmp_path / "typo.yaml"
    path.write_text(TYPO_EXPERIMENT)
    created = {"id": "abc123", "skipped_items": [], "warnings": [],
               "jobs": [_job("vllm", "plain", "gsm8k", "pending")]}
    final = _finished([_job("vllm", "plain", "gsm8k", "completed")])
    with patch(f"{CLIENT}.post", side_effect=[created, {"status": "started"}]), \
         patch(f"{CLIENT}.get", return_value=final):
        result = runner.invoke(app, ["experiment", "run", str(path)])

    assert "Did not complete" not in result.output and "Warning" not in result.output


def test_the_status_of_a_finished_experiment_lists_what_did_not_complete():
    record = _finished([
        _job("omlx", "qwen", "load_testing:load:1", "failed", "omlx is not installed"),
        _job("openai", "gpt", "load_testing:load:1", "cancelled"),
        _job("vllm", "qwen", "load_testing:load:1", "completed"),
    ], status="failed")
    with patch(f"{CLIENT}.get", return_value=record):
        result = runner.invoke(app, ["experiment", "status", "abc123"], env={"COLUMNS": "200"})

    assert "Did not complete (2)" in result.output
    assert "omlx / qwen / load_testing:load:1: failed: omlx is not installed" in result.output
    assert "openai / gpt / load_testing:load:1: cancelled" in result.output


def test_the_status_of_a_running_experiment_does_not_list_failures_yet():
    record = _finished([_job("omlx", "qwen", "gsm8k", "failed", "boom"),
                        _job("vllm", "qwen", "gsm8k", "running")], status="running")
    with patch(f"{CLIENT}.get", return_value=record):
        result = runner.invoke(app, ["experiment", "status", "abc123"], env={"COLUMNS": "200"})

    assert "Did not complete" not in result.output


def test_load_test_levels_count_as_jobs_too():
    """catalogue.yaml has no benchmarks: its jobs are 8 pairs x 3 concurrency levels x 1 mode."""
    result = runner.invoke(app, ["experiment", "validate", str(EXAMPLES / "catalogue.yaml")])

    assert "24 jobs" in result.output


def test_an_invalid_experiment_file_is_reported_and_fails(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: x\nproviders:\n  - type: vllm\nmodels: [m]\n")

    result = runner.invoke(app, ["experiment", "validate", str(bad)])

    assert result.exit_code == 1
    assert "launcher_template" in result.output


@pytest.mark.parametrize(("value", "kind", "expected"), [
    ("4", "integer", 4),
    ("0.85", "number", 0.85),
    ("yes", "boolean", True),
    ("off", "boolean", False),
    ("abc", "integer", "abc"),  # left for the API to reject with the option's name
    ("text", "string", "text"),
    ("text", None, "text"),
])
def test_a_wizard_answer_takes_the_type_the_option_declares(value, kind, expected):
    assert experiment_commands._coerce_option(value, kind) == expected


def test_the_wizard_builds_a_definition_and_keeps_unchanged_defaults_out_of_the_options():
    answers = iter([
        "wizard-run",   # experiment name
        "vllm",         # launcher template
        "2",            # tensor parallel size (changed)
        "0.9",          # GPU memory (unchanged default)
        "False",        # trust remote code (unchanged default)
        "org/model",    # models
        "gsm8k",        # benchmarks
        "sequential",   # mode
    ])

    with patch(f"{CLIENT}.get", return_value=PROVIDERS), \
         patch("typer.prompt", side_effect=lambda *args, **kwargs: next(answers)):
        definition = experiment_commands._interactive_wizard()

    assert definition.providers[0].launcher_template == "vllm"
    assert definition.providers[0].options == {"tensor_parallel_size": 2}
    assert [model.name for model in definition.models] == ["org/model"]
    assert definition.benchmarks == ["gsm8k"]


def test_creating_an_experiment_posts_its_definition_to_the_api():
    with patch(f"{CLIENT}.post", return_value={"id": "abc123"}) as post:
        result = runner.invoke(app, ["experiment", "create", str(EXAMPLES / "quickstart.yaml")])

    assert result.exit_code == 0
    assert "abc123" in result.output
    path, body = post.call_args.args[0], post.call_args.kwargs["json"]
    assert path == "/experiments"
    assert body["providers"][0]["launcher_template"]


def test_models_are_listed_only_for_an_endpoint_that_is_already_running():
    with patch(f"{CLIENT}.post", return_value={"models": [{"id": "gpt-x"}]}) as post:
        result = runner.invoke(app, ["models", "list", "-p", "openai_compatible", "--endpoint", "http://x/v1",
                                     "--api-key", "${OPENAI_API_KEY}"])

    assert result.exit_code == 0
    assert "gpt-x" in result.output
    assert post.call_args.args[0] == "/providers/openai_compatible/models"
    assert post.call_args.kwargs["json"] == {"endpoint": "http://x/v1", "api_key": "${OPENAI_API_KEY}"}
