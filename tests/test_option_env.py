"""``${VAR}`` references in provider options: keys and tokens read from the environment."""

import pytest

from infrastructure.providers.option_env import (
    EnvironmentReferenceError,
    expand_options,
    has_reference,
    mask_secrets,
    missing_variables,
    referenced_values,
)

ENV = {"OPENAI_API_KEY": "sk-secret", "BASE_URL": "https://api.example.com/v1", "EMPTY": "", "BLANK": "  "}


def test_a_reference_is_replaced_by_the_value_of_the_variable():
    assert expand_options({"api_key": "${OPENAI_API_KEY}"}, ENV) == {"api_key": "sk-secret"}


def test_a_reference_can_sit_inside_a_longer_text():
    options = {"endpoint": "${BASE_URL}/chat", "note": "a-${OPENAI_API_KEY}-b"}
    assert expand_options(options, ENV) == {
        "endpoint": "https://api.example.com/v1/chat", "note": "a-sk-secret-b",
    }


def test_an_unset_variable_names_both_the_variable_and_the_option():
    with pytest.raises(EnvironmentReferenceError, match=r"NOPE.*api_key|api_key.*NOPE"):
        expand_options({"api_key": "${NOPE}"}, ENV)


def test_the_error_never_contains_the_values_of_other_variables():
    with pytest.raises(EnvironmentReferenceError) as error:
        expand_options({"api_key": "${OPENAI_API_KEY}", "token": "${NOPE}"}, ENV)
    assert "sk-secret" not in str(error.value)


def test_a_default_is_used_when_the_variable_is_unset_or_empty():
    options = {"a": "${NOPE:-fallback}", "b": "${EMPTY:-fallback}", "c": "${NOPE:-}"}
    assert expand_options(options, ENV) == {"a": "fallback", "b": "fallback", "c": ""}


def test_a_default_never_wins_over_a_value():
    assert expand_options({"a": "${BASE_URL:-other}"}, ENV) == {"a": "https://api.example.com/v1"}


def test_a_variable_set_to_empty_counts_as_not_set():
    """`OPENAI_API_KEY=` in a .env would otherwise end up as "no key" without a word."""
    with pytest.raises(EnvironmentReferenceError, match="EMPTY"):
        expand_options({"api_key": "${EMPTY}"}, ENV)
    assert missing_variables({"api_key": "${EMPTY}"}, ENV) == {"api_key": ["EMPTY"]}


@pytest.mark.parametrize("value", ["$HOME", "pa$$word", "$", "${", "${1BAD}", "{OPENAI_API_KEY}", 7, 1.5, True, None])
def test_anything_that_is_not_a_reference_passes_through_untouched(value):
    assert expand_options({"x": value}, ENV) == {"x": value}
    assert not has_reference(value)


def test_references_inside_lists_and_mappings_are_expanded():
    options = {"extra_args": ["--api-key", "${OPENAI_API_KEY}", 3], "nested": {"k": "${BASE_URL}"}}
    assert expand_options(options, ENV) == {
        "extra_args": ["--api-key", "sk-secret", 3], "nested": {"k": "https://api.example.com/v1"},
    }


def test_the_options_given_are_not_modified():
    options = {"api_key": "${OPENAI_API_KEY}", "extra_args": ["${BASE_URL}"]}
    expand_options(options, ENV)
    assert options == {"api_key": "${OPENAI_API_KEY}", "extra_args": ["${BASE_URL}"]}


def test_missing_variables_lists_every_unset_reference_by_option():
    options = {"api_key": "${NOPE}", "hf_token": "${ALSO_NOPE:-x}", "endpoint": "${BASE_URL}/${THIRD}"}
    assert missing_variables(options, ENV) == {"api_key": ["NOPE"], "endpoint": ["THIRD"]}


def test_nothing_is_missing_when_there_are_no_references():
    assert missing_variables({"gpu_layers": 3, "api_key": "literal"}, ENV) == {}


def test_the_real_environment_is_the_default(monkeypatch):
    monkeypatch.setenv("BENCHLAB_TEST_KEY", "from-process")
    assert expand_options({"k": "${BENCHLAB_TEST_KEY}"}) == {"k": "from-process"}


def test_secrets_are_masked_in_text_that_may_be_logged():
    options = {"api_key": "sk-secret", "hf_token": "hf_abc", "endpoint": "http://x", "gpus": "all"}

    shown = mask_secrets("serve --api-key sk-secret --token hf_abc --host http://x", options)

    assert shown == "serve --api-key *** --token *** --host http://x"


def test_nothing_is_masked_when_a_secret_is_empty_or_not_text():
    options = {"api_key": "", "hf_token": None, "x": 5}

    assert mask_secrets("a b c", options) == "a b c"


def test_the_values_read_from_the_environment_are_listed_for_masking():
    options = {"extra_args": ["--api-key", "${OPENAI_API_KEY}"], "endpoint": "${BASE_URL}", "gpus": "all"}

    assert set(referenced_values(options, ENV)) == {"sk-secret", "https://api.example.com/v1"}


def test_text_is_masked_with_the_values_read_from_the_environment():
    shown = mask_secrets("serve --api-key sk-live-abc --n 1", {"gpus": "all"}, ("sk-live-abc", "1"))

    assert shown == "serve --api-key *** --n 1"


def test_a_variable_holding_only_spaces_counts_as_not_set():
    with pytest.raises(EnvironmentReferenceError, match="BLANK"):
        expand_options({"api_key": "${BLANK}"}, ENV)


def test_the_value_of_the_variable_is_listed_not_the_text_around_it():
    """`--api-key "${K}"` expands to a string that never appears in the argument list: the value does."""
    options = {"extra_args": '--api-key "${OPENAI_API_KEY}"', "endpoint": "${BASE_URL}/chat"}

    assert set(referenced_values(options, ENV)) == {"sk-secret", "https://api.example.com/v1"}


def test_a_secret_is_masked_in_its_shell_quoted_form_too():
    import shlex

    secret = "pa ss'wd-123456"

    shown = mask_secrets(f"serve --key {shlex.quote(secret)} --x 1", {}, (secret,))

    assert shown == "serve --key *** --x 1"
