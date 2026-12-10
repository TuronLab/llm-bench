"""``${VAR}`` references in provider options.

A provider option (an API key, a token, an endpoint) may refer to an
environment variable instead of holding its value::

    options:
      api_key: ${OPENAI_API_KEY}
      endpoint: ${OPENAI_BASE_URL:-https://api.openai.com/v1}

The reference is what gets stored with the experiment; the value is read from
the API process's environment only when a server is launched, so a secret kept
in the environment is never written to ``experiments/``. A variable that is
unset **or empty** is an error, because an empty key would silently mean "no
key"; ``${NAME:-default}`` supplies a default for both cases. Nothing else is
expanded: a bare ``$NAME`` is left alone, so a literal password may contain ``$``.
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Any, Mapping, Optional

# Options that hold credentials: never shown in logs or the results.
SECRET_OPTIONS = frozenset({"api_key", "hf_token"})

_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _is_set(value: Optional[str]) -> bool:
    """A variable holding nothing, or only spaces, is as good as unset."""
    return value is not None and bool(value.strip())


class EnvironmentReferenceError(ValueError):
    """An option refers to an environment variable that is not set."""


def has_reference(value: Any) -> bool:
    """Whether ``value`` (or anything inside a list or mapping) holds a ``${VAR}`` reference."""
    if isinstance(value, str):
        return _REFERENCE.search(value) is not None
    if isinstance(value, Mapping):
        return any(has_reference(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_reference(item) for item in value)
    return False


def _unset_names(value: Any, environ: Mapping[str, str]) -> list[str]:
    """Names of the variables ``value`` refers to that are unset or empty and have no default."""
    if isinstance(value, str):
        return [
            match.group(1) for match in _REFERENCE.finditer(value)
            if not _is_set(environ.get(match.group(1))) and match.group(2) is None
        ]
    if isinstance(value, Mapping):
        return [name for item in value.values() for name in _unset_names(item, environ)]
    if isinstance(value, (list, tuple)):
        return [name for item in value for name in _unset_names(item, environ)]
    return []


def missing_variables(
    options: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None
) -> dict[str, list[str]]:
    """The unset variables each option refers to, by option name (empty when all are available)."""
    environ = os.environ if environ is None else environ
    found = {key: _unset_names(value, environ) for key, value in options.items()}
    return {key: names for key, names in found.items() if names}


def _variable_text(match: re.Match[str], environ: Mapping[str, str]) -> str:
    """What one ``${NAME}`` stands for: the variable if it holds something, else its default."""
    current = environ.get(match.group(1))
    return current if _is_set(current) else (match.group(2) or "")


def _expand(value: Any, environ: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        def fill(match: re.Match[str]) -> str:
            return _variable_text(match, environ)

        return _REFERENCE.sub(fill, value)
    if isinstance(value, Mapping):
        return {key: _expand(item, environ) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_expand(item, environ) for item in value]
    return value


def expand_options(
    options: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None
) -> dict[str, Any]:
    """A copy of ``options`` with every ``${VAR}`` replaced by its value.

    Raises ``EnvironmentReferenceError`` naming each unset variable and the
    option that refers to it (never a value).
    """
    environ = os.environ if environ is None else environ
    missing = missing_variables(options, environ)
    if missing:
        raise EnvironmentReferenceError(describe_missing(missing))
    return {key: _expand(value, environ) for key, value in options.items()}


def describe_missing(missing: Mapping[str, list[str]]) -> str:
    """A sentence naming the unset variables, for an error message."""
    parts = [f"{', '.join(names)} (option '{option}')" for option, names in missing.items()]
    return (
        f"Environment variable(s) not set (or empty) in the API's environment: {'; '.join(parts)}. "
        "Export them (or put them in .env) and restart the API."
    )


def _strings_in(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [text for item in value.values() for text in _strings_in(item)]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _strings_in(item)]
    return []


def referenced_values(
    options: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None
) -> tuple[str, ...]:
    """The value of every variable an option refers to (not the text around it).

    These must never be logged or stored, whatever the option is called.
    """
    environ = os.environ if environ is None else environ
    found = [
        _variable_text(match, environ)
        for value in options.values() for leaf in _strings_in(value)
        for match in _REFERENCE.finditer(leaf)
    ]
    return tuple(dict.fromkeys(text for text in found if text))


# Shorter values read from the environment (a port, a flag) are not secrets and, replaced
# everywhere they occur, would turn a log line into noise.
MIN_MASKED_LENGTH = 6


def mask_secrets(text: str, options: Mapping[str, Any], referenced: tuple[str, ...] = ()) -> str:
    """``text`` with credentials replaced by ``***``, for logging.

    Credentials are the values of the secret options (any length) and the values read
    from the environment (``referenced``, see ``referenced_values``).
    """
    secrets = [options.get(key) for key in SECRET_OPTIONS]
    secrets += [value for value in referenced if len(value) >= MIN_MASKED_LENGTH]
    texts = {value for value in secrets if isinstance(value, str) and value}
    texts |= {shlex.quote(value) for value in texts}  # a command line shows it quoted
    for secret in sorted(texts, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text
