from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from agent_server.core import typed_forms
from scripts.export_typed_form_module import connector_module

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "contracts/protocol/1.0"
CASES = json.loads((CONTRACT / "typed-form-cases.json").read_text(encoding="utf-8"))


@pytest.fixture(params=["server", "connector"])
def api(request):
    if request.param == "server":
        return typed_forms
    name = "standalone_connector_typed_forms"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "connector/connector/runtime_protocol/typed_forms.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def form(fields):
    return {"component": "typedForm", "version": 1, "fields": fields}


@pytest.mark.parametrize("case", CASES["valid"], ids=lambda case: case["name"])
def test_shared_valid_cases(api, case):
    definition = api.parse_typed_form(form(case["fields"]))
    assert (
        api.validate_typed_answers(definition, {"answers": case["answers"]})
        == case["answers"]
    )
    action = api.typed_form_action(definition)
    assert action["input"]["uiSchema"]["component"] == "typedForm"
    Draft202012Validator.check_schema(action["input"]["schema"])
    Draft202012Validator(action["input"]["schema"]).validate(
        {"answers": case["answers"]}
    )


@pytest.mark.parametrize("case", CASES["invalidAnswers"], ids=lambda case: case["name"])
def test_shared_invalid_answers(api, case):
    definition = api.parse_typed_form(form(case["fields"]))
    with pytest.raises(api.TypedFormValidationError):
        api.validate_typed_answers(definition, {"answers": case["answers"]})


@pytest.mark.parametrize(
    "case", CASES["invalidDefinitions"], ids=lambda case: case["name"]
)
def test_shared_invalid_definitions(api, case):
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(form(case["fields"]))


@pytest.mark.parametrize("value", [True, 1.0, "1", 2, None])
def test_component_and_version_are_explicit_and_strict(api, value):
    payload = form([{"key": "x", "type": "boolean"}])
    payload["version"] = value
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(payload)
    payload.pop("version")
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(payload)
    payload["version"] = 1
    payload.pop("component")
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(payload)


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), -float("inf"), "NaN", "Infinity"]
)
def test_nonfinite_values_never_enter_the_wire(api, value):
    definition = api.parse_typed_form(form([{"key": "x", "type": "number"}]))
    with pytest.raises(api.TypedFormValidationError):
        api.validate_typed_answers(definition, {"answers": {"x": value}})
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(form([{"key": "x", "type": "number", "default": value}]))


def test_structural_schema_does_not_replace_semantic_validation(api):
    definition = api.parse_typed_form(
        form(
            [
                {"key": "a", "type": "boolean"},
                {
                    "key": "b",
                    "type": "string",
                    "when": [{"key": "a", "op": "eq", "value": True}],
                },
            ]
        )
    )
    payload = {"answers": {"a": False, "b": "stale"}}
    Draft202012Validator(api.typed_form_action(definition)["input"]["schema"]).validate(
        payload
    )
    with pytest.raises(api.TypedFormValidationError, match="inactive"):
        api.validate_typed_answers(definition, payload)


def test_mixed_contract_fixture_preserves_typed_values_and_visible_defaults(api):
    definition = api.parse_typed_form(
        json.loads(
            (CONTRACT / "fixtures/valid/typed-form/mixed.json").read_text(
                encoding="utf-8"
            )
        )
    )
    answers = json.loads(
        (CONTRACT / "fixtures/valid/typed-form-answers/falsy.json").read_text(
            encoding="utf-8"
        )
    )
    result = api.validate_typed_answers(definition, answers)
    assert result == answers["answers"]
    assert type(result["count"]) is int
    assert type(result["enabled"]) is bool
    ui = api.typed_form_action(definition)["input"]["uiSchema"]
    assert ui["fields"][1]["default"] == 0
    assert ui["fields"][3]["default"] is False
    assert ui["fields"][4]["default"] == []


def test_limits_and_safe_errors(api):
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(
            form([{"key": str(i), "type": "boolean"} for i in range(65)])
        )
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(
            form(
                [
                    {
                        "key": "x",
                        "type": "string",
                        "options": [
                            {"value": str(i), "label": "v"} for i in range(129)
                        ],
                    }
                ]
            )
        )
    with pytest.raises(api.TypedFormValidationError):
        api.parse_typed_form(
            form([{"key": "x", "type": "string", "description": "密" * 131073}])
        )
    definition = api.parse_typed_form(form([{"key": "x", "type": "string"}]))
    with pytest.raises(api.TypedFormValidationError) as caught:
        api.validate_typed_answers(
            definition, {"answers": {"x": "SYNTHETIC_PRIVATE_TEXT" * 4096}}
        )
    assert "SYNTHETIC_PRIVATE_TEXT" not in str(caught.value)
    for payload in ({}, {"answers": {}, "context": {}}, {"answers": {"x": {}}}):
        with pytest.raises(api.TypedFormValidationError):
            api.validate_typed_answers(definition, payload)


def test_connector_generated_module_is_fresh_and_standalone(tmp_path):
    source = ROOT / "connector/connector/runtime_protocol/typed_forms.py"
    assert source.read_bytes().replace(b"\r\n", b"\n") == connector_module(ROOT)
    # A standalone module in an otherwise empty directory, with no Server path.
    (tmp_path / "typed_forms.py").write_bytes(source.read_bytes())
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import typed_forms; "
                "assert not any(n.startswith(('agent_server', 'fastapi')) for n in sys.modules); "
                "assert typed_forms.parse_typed_form({'component':'typedForm','version':1,"
                "'fields':[{'key':'b','type':'boolean'}]})"
            ),
        ],
        cwd=tmp_path,
        check=True,
    )
