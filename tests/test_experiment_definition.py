"""How an experiment YAML names launchers and catalogues its models."""

import pytest
from pydantic import ValidationError

from infrastructure.storage.schemas import ExperimentDefinition, ModelSpec, ProviderSpec


def _definition(**overrides):
    data = {
        "name": "x",
        "providers": [{"launcher_template": "vllm"}],
        "models": ["org/model"],
    }
    return ExperimentDefinition(**{**data, **overrides})


# -- providers --------------------------------------------------------------


def test_a_provider_names_its_launcher_template():
    spec = ProviderSpec(launcher_template="llamacpp-docker", options={"gpu_layers": 1})
    assert spec.key == "llamacpp-docker"
    assert spec.instance_name == "llamacpp-docker"
    assert spec.resolve_template().is_docker


@pytest.mark.parametrize("extra", [
    {"command": "my-server --model {model} --port {port}"},
    {"launcher": {"env": {"A": "b"}}},
    {"type": "vllm"},
    {"keep_alive": True},
    {"keep_alive": False},
])
def test_what_the_experiment_cannot_say_is_rejected(extra):
    """The YAML only picks a launcher and sets its options: the command it runs comes from the
    launcher's own file, never from whatever reached the API."""
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ProviderSpec(launcher_template="vllm", **extra)


def test_an_instance_name_does_not_change_the_launcher_key():
    spec = ProviderSpec(launcher_template="vllm", name="vllm-a100")
    assert spec.key == "vllm"
    assert spec.instance_name == "vllm-a100"


def test_unknown_launcher_template_lists_the_valid_ones():
    with pytest.raises(ValidationError, match="Unknown launcher_template 'nope'.*vllm"):
        ProviderSpec(launcher_template="nope")


def test_a_provider_needs_a_launcher_template():
    with pytest.raises(ValidationError, match="launcher_template"):
        ProviderSpec(name="x")


def test_misspelled_options_of_a_builtin_launcher_are_rejected():
    with pytest.raises(ValidationError, match="gpu_layer.*gpu_layers"):
        ProviderSpec(launcher_template="llamacpp", options={"gpu_layer": 1})


def test_docker_flags_cannot_be_added_to_a_docker_launcher():
    with pytest.raises(ValidationError, match="docker_args"):
        ProviderSpec(launcher_template="vllm-docker", options={"docker_args": ["--privileged"]})


def test_keys_and_tokens_may_refer_to_the_environment():
    endpoint = ProviderSpec(launcher_template="openai_compatible", options={
        "endpoint": "${OPENAI_BASE_URL:-https://api.openai.com/v1}", "api_key": "${OPENAI_API_KEY}"})
    gated = ProviderSpec(launcher_template="vllm", options={"hf_token": "${HF_TOKEN}"})

    assert endpoint.options["api_key"] == "${OPENAI_API_KEY}"
    assert gated.options["hf_token"] == "${HF_TOKEN}"


# -- models -----------------------------------------------------------------


def test_a_plain_model_name_is_served_under_that_name_by_every_launcher():
    model = ModelSpec.model_validate("llama3.2:1b")
    assert model.name == "llama3.2:1b"
    assert model.identifier_for("ollama") == "llama3.2:1b"
    assert model.identifier_for("anything") == "llama3.2:1b"


def test_a_catalogued_model_names_what_each_launcher_serves():
    model = ModelSpec(name="qwen", serve={"vllm": "Qwen/Qwen3", "llamacpp": "unsloth/Qwen3-GGUF:Q4_K_M"})
    assert model.identifier_for("vllm") == "Qwen/Qwen3"
    assert model.identifier_for("llamacpp") == "unsloth/Qwen3-GGUF:Q4_K_M"
    assert model.identifier_for("ollama") is None


def test_models_serialize_back_to_the_shape_they_were_written_in():
    plain = ModelSpec.model_validate("m")
    assert plain.model_dump(mode="json") == "m"
    catalogued = ModelSpec(name="m", serve={"vllm": "org/m"})
    assert catalogued.model_dump(mode="json") == {"name": "m", "serve": {"vllm": "org/m"}}


def test_a_definition_accepts_strings_and_catalogue_entries_together():
    definition = _definition(models=["plain", {"name": "cat", "serve": {"vllm": "org/cat"}}])
    assert [m.name for m in definition.models] == ["plain", "cat"]
    assert definition.model_dump(mode="json")["models"] == ["plain", {"name": "cat", "serve": {"vllm": "org/cat"}}]


def test_model_names_must_be_unique():
    with pytest.raises(ValidationError, match="unique"):
        _definition(models=["a", "a"])


def test_a_catalogue_key_that_names_no_launcher_warns_and_suggests_the_closest_one():
    definition = _definition(models=[{"name": "m", "serve": {"vlmm": "org/m"}}])

    warnings = definition.catalogue_warnings()

    assert any("vlmm" in warning and "did you mean 'vllm'" in warning for warning in warnings)


def test_a_catalogue_key_with_no_close_launcher_is_still_reported_without_a_suggestion():
    definition = _definition(models=[{"name": "m", "serve": {"zzzzzz": "org/m", "vllm": "org/m"}}])

    warnings = definition.catalogue_warnings()

    assert any("zzzzzz" in warning and "did you mean" not in warning for warning in warnings)


def test_a_catalogue_may_mention_launchers_the_experiment_does_not_use():
    _definition(models=[{"name": "m", "serve": {"vllm": "org/m", "llamacpp": "x:Q4_K_M", "omlx": "y"}}])


def test_a_model_no_provider_can_serve_warns_that_it_will_not_run():
    definition = _definition(models=[{"name": "m", "serve": {"omlx": "org/m"}}])

    warnings = definition.catalogue_warnings()

    assert len(warnings) == 1
    assert "'m' will not run" in warnings[0] and "vllm" in warnings[0]


def test_a_launcher_without_an_entry_for_a_catalogued_model_warns_and_says_where_it_runs():
    definition = _definition(
        providers=[{"launcher_template": "vllm"}, {"launcher_template": "llamacpp"}],
        models=[{"name": "m", "serve": {"vllm": "org/m"}}],
    )

    warnings = definition.catalogue_warnings()

    assert len(warnings) == 1
    assert "'m'" in warnings[0] and "llamacpp" in warnings[0] and "runs on: vllm" in warnings[0]


def test_plain_names_and_complete_catalogues_give_no_warnings():
    definition = _definition(
        providers=[{"launcher_template": "vllm"}, {"launcher_template": "llamacpp"}],
        models=["plain", {"name": "m", "serve": {"vllm": "org/m", "llamacpp": "x:Q4_K_M", "omlx": "y"}}],
    )

    assert definition.catalogue_warnings() == []


# -- definition -------------------------------------------------------------


def test_provider_instance_names_must_be_unique():
    with pytest.raises(ValidationError, match="unique"):
        _definition(providers=[{"launcher_template": "vllm"}, {"launcher_template": "vllm"}])


def test_two_instances_of_a_launcher_can_be_told_apart_by_name():
    definition = _definition(providers=[{"launcher_template": "vllm", "name": "a"},
                                        {"launcher_template": "vllm", "name": "b"}])
    assert [p.instance_name for p in definition.providers] == ["a", "b"]


def test_the_singular_provider_is_not_a_field_any_more():
    with pytest.raises(ValidationError, match="providers"):
        ExperimentDefinition(name="x", provider={"launcher_template": "vllm"}, models=["m"])


def test_a_load_test_needs_named_modes():
    with pytest.raises(ValidationError, match="modes|at least one mode"):
        _definition(load_testing={"concurrent_users": [1], "input": "hello"})


# --- options and identifiers coming from the dashboard or a hand-written YAML ----------------------


def test_the_options_of_a_provider_are_converted_when_the_experiment_is_defined():
    spec = ProviderSpec(launcher_template="vllm", options={
        "tensor_parallel_size": "2", "gpu_memory_utilization": "", "extra_args": "--seed 7",
    })

    assert spec.options == {"tensor_parallel_size": 2, "extra_args": ["--seed", "7"]}


def test_a_wrongly_typed_option_fails_the_definition_and_names_the_option():
    with pytest.raises(ValidationError, match="tensor_parallel_size"):
        ProviderSpec(launcher_template="vllm", options={"tensor_parallel_size": "two"})


def test_a_reference_to_the_environment_survives_the_conversion_of_options():
    spec = ProviderSpec(launcher_template="vllm", options={"tensor_parallel_size": "${TP}"})

    assert spec.options == {"tensor_parallel_size": "${TP}"}


@pytest.mark.parametrize("name", ["-rf", "--help", "-"])
def test_a_model_name_cannot_start_with_a_dash(name):
    """It would be read as a flag by `vllm serve <model>` and the like."""
    with pytest.raises(ValidationError, match="start with"):
        ModelSpec(name=name)


def test_a_catalogue_identifier_cannot_start_with_a_dash_either():
    with pytest.raises(ValidationError, match="start with"):
        ModelSpec(name="m", serve={"vllm": "--trust-remote-code"})


def test_a_blank_catalogue_identifier_is_rejected():
    with pytest.raises(ValidationError, match="blank"):
        ModelSpec(name="m", serve={"vllm": "  "})


# --- extra_harness_args: flags of lm_eval that may be set from an experiment ---------------------


@pytest.mark.parametrize("flag", [
    "model", "model_args", "tasks", "output_path", "include_path", "wandb_args", "hf_hub_log_args",
    "trust_remote_code", "use_cache", "log_samples", "device",
])
def test_harness_flags_that_load_code_or_redirect_the_run_are_refused(flag):
    """`model_args: pretrained=x,trust_remote_code=True` would run a repository's code as you."""
    with pytest.raises(ValidationError, match=flag):
        _definition(extra_harness_args={flag: "x"})


def test_the_ordinary_harness_flags_are_accepted():
    args = {"limit": 50, "num_fewshot": 5, "batch_size": 1, "apply_chat_template": True, "seed": 3,
            "gen_kw": {"temperature": 0, "top_p": 1}, "system_instruction": "Be brief."}

    assert _definition(extra_harness_args=args).extra_harness_args == args


@pytest.mark.parametrize("args", [
    {"limit": [1, 2]}, {"limit": {"a": 1}}, {"gen_kw": "a=b"}, {"gen_kw": {"a": [1]}},
    {"system_instruction": "--include_path"},
])
def test_a_harness_value_is_a_plain_value(args):
    with pytest.raises(ValidationError, match=next(iter(args))):
        _definition(extra_harness_args=args)


@pytest.mark.parametrize("task", ["/tmp/tasks/evil.yaml", "../x", "--include_path", "a b", "a,b", "", "tasks\\x"])
def test_a_benchmark_is_the_name_of_a_task_never_a_path_or_a_flag(task):
    """lm_eval loads a task given as a file path, including the Python it references."""
    with pytest.raises(ValidationError, match="benchmark"):
        _definition(benchmarks=[task])


@pytest.mark.parametrize("task", ["mmlu", "gsm8k", "truthfulqa_gen", "ceval-valid_accountant", "mmlu_pro.law", "arc:challenge"])
def test_ordinary_task_names_are_accepted(task):
    assert _definition(benchmarks=[task]).benchmarks == [task]


# -- memory limit and load-test flags ----------------------------------------------------------


def _with_limit(monkeypatch, value=None):
    monkeypatch.delenv("MAX_MEMORY", raising=False)
    if value:
        monkeypatch.setenv("MAX_MEMORY", value)


def test_a_provider_that_cannot_cap_memory_warns_with_the_reason(monkeypatch):
    _with_limit(monkeypatch)
    definition = _definition(providers=[
        {"launcher_template": "llamacpp", "options": {"memory_limit": "8GB"}},
        {"launcher_template": "omlx", "options": {"memory_limit": "8GB"}},
    ])

    warnings = definition.memory_limit_warnings()

    assert len(warnings) == 1
    assert "'llamacpp'" in warnings[0] and "8GB" in warnings[0] and "llama-server" in warnings[0]
    assert "ignored" in warnings[0]


def test_the_environment_limit_applies_to_every_provider(monkeypatch):
    _with_limit(monkeypatch, "50%")
    definition = _definition(providers=[{"launcher_template": "vllm"}, {"launcher_template": "mlx_lm"},
                                        {"launcher_template": "openai_compatible", "name": "hosted",
                                         "options": {"endpoint": "http://x/v1"}}])

    warnings = definition.memory_limit_warnings()

    assert [("'mlx_lm'" in w) or ("'hosted'" in w) for w in warnings] == [True, True]
    assert any("remote" in warning for warning in warnings)


def test_no_limit_means_no_memory_warnings(monkeypatch):
    _with_limit(monkeypatch)

    assert _definition(providers=[{"launcher_template": "llamacpp"}]).memory_limit_warnings() == []


def test_a_limit_that_is_still_a_reference_is_not_judged_before_it_is_read(monkeypatch):
    _with_limit(monkeypatch)
    definition = _definition(providers=[{"launcher_template": "llamacpp", "options": {"memory_limit": "${CAP}"}}])

    assert definition.memory_limit_warnings() == []


def test_the_warnings_of_an_experiment_are_the_catalogue_and_memory_ones_together(monkeypatch):
    _with_limit(monkeypatch, "8")
    definition = _definition(
        providers=[{"launcher_template": "llamacpp"}],
        models=[{"name": "m", "serve": {"vlmm": "org/m"}}],
    )

    warnings = definition.warnings()

    assert any("vlmm" in warning for warning in warnings) and any("llamacpp" in w and "ignored" in w for w in warnings)


LOAD = {"concurrent_users": [1], "modes": [{"name": "load", "input": "hi"}]}


def test_extra_args_cannot_reenable_a_cache_in_an_experiment_with_load_testing():
    with pytest.raises(ValidationError, match="--enable-prefix-caching"):
        _definition(providers=[{"launcher_template": "vllm", "options": {"extra_args": ["--enable-prefix-caching"]}}],
                    load_testing=LOAD)


def test_a_string_of_extra_args_is_checked_the_way_a_shell_would_split_it():
    with pytest.raises(ValidationError, match="--cache-reuse"):
        _definition(providers=[{"launcher_template": "llamacpp",
                                "options": {"extra_args": "--threads 4 --cache-reuse=256"}}], load_testing=LOAD)


def test_the_same_extra_args_are_fine_for_an_experiment_without_load_testing():
    _definition(providers=[{"launcher_template": "vllm", "options": {"extra_args": ["--enable-prefix-caching"]}}])


def test_ordinary_extra_args_pass_in_a_load_test():
    _definition(providers=[{"launcher_template": "vllm", "options": {"extra_args": ["--enforce-eager"]}}],
                load_testing=LOAD)


def test_a_flag_next_to_a_reference_is_still_caught_when_the_experiment_is_validated():
    with pytest.raises(ValidationError, match="--enable-prefix-caching"):
        _definition(providers=[{"launcher_template": "vllm",
                                "options": {"extra_args": "--enable-prefix-caching ${EXTRA}"}}], load_testing=LOAD)


def test_the_environment_limit_overriding_an_explicit_vllm_setting_is_said_out_loud(monkeypatch):
    _with_limit(monkeypatch, "8GB")
    definition = _definition(providers=[{"launcher_template": "vllm", "options": {"gpu_memory_utilization": 0.5}},
                                        {"launcher_template": "vllm", "name": "plain"}])

    warnings = definition.memory_limit_warnings()

    assert len(warnings) == 1
    assert "'vllm'" in warnings[0] and "gpu_memory_utilization" in warnings[0] and "MAX_MEMORY" in warnings[0]
