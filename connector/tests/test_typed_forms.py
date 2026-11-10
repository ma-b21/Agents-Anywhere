from __future__ import annotations

import json
from pathlib import Path

import pytest

from connector.runtime_protocol.interactions import (
    InputRequestForm,
    InputRequestOption,
    InputRequestQuestion,
    InputRequestValidationError,
)
from connector.runtime_protocol.typed_forms import (
    TypedFormValidationError,
    parse_typed_form,
    validate_typed_answers,
)

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads(
    (ROOT / "contracts/protocol/1.0/typed-form-cases.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", CASES["valid"], ids=lambda case: case["name"])
def test_shared_valid_cases(case):
    definition = parse_typed_form(
        {"component": "typedForm", "version": 1, "fields": case["fields"]}
    )
    assert (
        validate_typed_answers(definition, {"answers": case["answers"]})
        == case["answers"]
    )


@pytest.mark.parametrize("case", CASES["invalidAnswers"], ids=lambda case: case["name"])
def test_shared_invalid_answers(case):
    definition = parse_typed_form(
        {"component": "typedForm", "version": 1, "fields": case["fields"]}
    )
    with pytest.raises(TypedFormValidationError):
        validate_typed_answers(definition, {"answers": case["answers"]})


@pytest.mark.parametrize(
    "case", CASES["invalidDefinitions"], ids=lambda case: case["name"]
)
def test_shared_invalid_definitions(case):
    with pytest.raises(TypedFormValidationError):
        parse_typed_form(
            {"component": "typedForm", "version": 1, "fields": case["fields"]}
        )


def test_codex_input_request_v1_remains_a_separate_contract():
    form = InputRequestForm(
        questions=(
            InputRequestQuestion(
                question_id="q",
                prompt="Choose",
                allow_custom=False,
                options=(InputRequestOption(option_id="o", label="Label"),),
            ),
        )
    )
    assert form.action()["input"]["uiSchema"]["component"] == "inputRequest"
    assert form.action()["input"]["uiSchema"]["version"] == 1
    assert form.parse_answers({"answers": {"q": {"optionIds": ["o"]}}})[
        "q"
    ].option_ids == ("o",)
    with pytest.raises(InputRequestValidationError):
        form.parse_answers({"answers": {"q": "o"}})
