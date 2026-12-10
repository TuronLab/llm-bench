"""Every shipped example experiment must stay valid against the current schema."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from infrastructure.storage.schemas import ExperimentDefinition

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = sorted((ROOT / "experiments" / "examples").glob("*.yaml"))
TEMPLATE = ROOT / "infrastructure" / "templates" / "experiment_template.yaml"


@pytest.mark.parametrize("path", [*EXAMPLES, TEMPLATE], ids=lambda path: path.name)
def test_the_experiment_file_validates(path):
    definition = ExperimentDefinition.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

    assert definition.providers
    assert definition.models


def test_the_examples_were_found():
    assert len(EXAMPLES) >= 10
