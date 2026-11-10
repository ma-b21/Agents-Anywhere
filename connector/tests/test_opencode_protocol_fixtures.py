from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator, ValidationError
from opencode_fakes import ScriptedOpenCodeTransport, sse_bytes

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "contracts" / "opencode" / "2.2.5"
FIXTURES = Path(__file__).parent / "fixtures" / "opencode" / "2.2.5"
COMMIT = "9bbb8ce18c80f099e0e448775f59d965ead40a21"
API = json.loads((CONTRACT / "openapi-slice.json").read_text(encoding="utf-8"))
CASES = json.loads((FIXTURES / "http.json").read_text(encoding="utf-8"))
EVENTS = json.loads((FIXTURES / "events.json").read_text(encoding="utf-8"))


def case(name: str) -> dict[str, Any]:
    return copy.deepcopy(next(value for value in CASES if value["name"] == name))


def validator(schema: dict[str, Any]) -> Draft202012Validator:
    return Draft202012Validator({**schema, "components": API["components"]})


def refs(value: Any):
    if isinstance(value, dict):
        if "$ref" in value:
            yield value["$ref"]
        for child in value.values():
            yield from refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from refs(child)


def test_slice_is_pinned_self_contained_and_schemas_are_valid():
    sources = json.loads((CONTRACT / "sources.json").read_text(encoding="utf-8"))
    assert API["source"]["commit"] == sources["commit"] == COMMIT
    assert API["source"]["tag"] == sources["tag"] == "v2.2.5"
    assert API["source"]["blob"] == "a9862f86ba6966150224a18e9468f3ae68fc6832"
    for ref in refs(API):
        assert ref.startswith("#/components/schemas/"), f"Non-local ref: {ref}"
        assert ref.removeprefix("#/components/schemas/") in API["components"]["schemas"]
    for schema in API["components"]["schemas"].values():
        Draft202012Validator.check_schema(schema)
    assert "Copyright (c) 2025 opencode" in (CONTRACT / "LICENSE.upstream").read_text()


@pytest.mark.parametrize("value", CASES, ids=lambda value: value["name"])
def test_synthetic_http_fixtures_match_pinned_upstream_schema(value):
    operation = API["paths"][value["operation"]["route"]][value["operation"]["method"]]
    allowed_query = {
        item["name"] for item in operation["parameters"] if item["in"] == "query"
    }
    for name in value["request"]["query"]:
        assert name in allowed_query or (
            name == "location[directory]" and "location" in allowed_query
        )
    if "json" in value["request"]:
        schema = operation["requestBody"]["content"]["application/json"]["schema"]
        validator(schema).validate(value["request"]["json"])
    response = operation["responses"][str(value["response"]["status"])]
    if "json" in value["response"]:
        validator(response["content"]["application/json"]["schema"]).validate(
            value["response"]["json"]
        )
    else:
        assert "content" not in response


@pytest.mark.parametrize(
    ("name", "mutate"),
    [
        ("prompt.steer", lambda body: body.update(delivery="interrupt-and-resend")),
        ("prompt.steer", lambda body: body.update(executionID="invented")),
        (
            "prompt.attachment_only",
            lambda body: body["files"][0].update(data="wrong-input-shape"),
        ),
        ("permission.reject", lambda body: body.update(decision="allow")),
    ],
)
def test_v1_or_invented_request_shapes_are_rejected(name, mutate):
    value = case(name)
    mutate(value["request"]["json"])
    schema = API["paths"][value["operation"]["route"]]["post"]["requestBody"][
        "content"
    ]["application/json"]["schema"]
    with pytest.raises(ValidationError):
        validator(schema).validate(value["request"]["json"])


@pytest.mark.parametrize("name", ["sessions.last", "messages.last"])
def test_terminal_page_cursor_may_be_omitted_by_pinned_schema(name):
    value = case(name)
    operation = API["paths"][value["operation"]["route"]]["get"]
    value["response"]["json"]["cursor"].pop("next")
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    validator(schema).validate(value["response"]["json"])


def test_admission_pagination_and_stop_are_not_invented_turn_protocols():
    admitted = case("prompt.steer")["response"]["json"]["data"]
    assert admitted["type"] == "user"
    assert admitted["delivery"] == "steer"
    assert "turnID" not in admitted and "executionID" not in admitted
    assert (
        case("sessions.first")["response"]["json"]["cursor"]["next"] == "fixture-next"
    )
    assert "order" not in case("messages.last")["request"]["query"]
    interrupt = API["paths"]["/api/session/{sessionID}/interrupt"]["post"]
    assert "requestBody" not in interrupt
    assert case("interrupt.idle_noop")["request"]["query"] == {"resume": "false"}
    assert case("interrupt.idle_noop")["response"]["json"] == {"interrupted": False}
    assert case("create.plan")["request"]["json"]["agent"] == "plan"


def test_typed_answer_and_hidden_defaults_are_not_flattened_into_strings():
    body = case("form.reply")["request"]["json"]["answer"]
    assert type(body["count"]) is int and body["count"] == 0
    assert type(body["confirm"]) is bool and body["confirm"] is False
    assert "targets" not in body and "local_default" not in body
    form = case("form.detail")["response"]["json"]["data"]
    assert form["state"]["status"] == "pending"
    validator({"$ref": "#/components/schemas/Form.Info"}).validate(
        next(
            event["data"]["form"]
            for event in EVENTS
            if event["id"] == "evt_fixture_global_form"
        )
    )


def test_fixture_events_use_native_envelope_and_ordinal_part_identity():
    for event in EVENTS:
        assert event["id"].startswith("evt_")
        assert "method" not in event and "params" not in event
        if "durable" in event:
            assert event["durable"]["aggregateID"] == event["data"]["sessionID"]
            assert event["durable"]["seq"] >= 0 and event["durable"]["version"] >= 1
        if event["type"] == "session.execution.started":
            assert set(event["data"]) == {"sessionID"}
        if event["type"].startswith("session.text."):
            assert event["data"]["ordinal"] == 0
            assert event["data"]["assistantMessageID"] == "msg_fixture_assistant"
        if event["type"].endswith(".delta") or event["type"].startswith("form."):
            assert "durable" not in event
    assert (
        next(event for event in EVENTS if event["type"] == "session.execution.failed")[
            "data"
        ]["error"]["type"]
        == "FixtureError"
    )


def test_fake_transport_exercises_cursor_queries_without_any_real_server():
    async def exercise():
        script = [case("sessions.first"), case("sessions.last")]
        transport = ScriptedOpenCodeTransport(script)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://opencode.invalid", trust_env=False
        ) as client:
            for step in script:
                response = await client.get(
                    "/api/session", params=step["request"]["query"]
                )
                assert response.json() == step["response"]["json"]
        transport.assert_finished()
        assert transport.closed and len(transport.requests) == 2

    asyncio.run(exercise())


def test_fake_sse_splits_utf8_and_disconnects_without_implicit_replay():
    async def exercise():
        wire = sse_bytes(EVENTS)
        transport = ScriptedOpenCodeTransport(
            [
                {
                    "request": {"method": "GET", "path": "/api/event", "query": {}},
                    "response": {
                        "status": 200,
                        "chunks": [
                            wire[index : index + 1] for index in range(len(wire))
                        ],
                        "disconnect": True,
                    },
                }
            ]
        )
        received = []
        async with httpx.AsyncClient(
            transport=transport, base_url="http://opencode.invalid"
        ) as client:
            with pytest.raises(httpx.ReadError, match="Synthetic SSE disconnect"):
                async with client.stream("GET", "/api/event") as response:
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            received.append(json.loads(line.removeprefix("data: ")))
        assert received == EVENTS
        transport.assert_finished()
        assert all(stream.closed for stream in transport.streams)
        assert len(transport.requests) == 1

    asyncio.run(exercise())


def test_fake_transport_can_reproduce_unknown_admission_without_resending():
    async def exercise():
        step = case("prompt.steer")
        step["raise"] = "timeout"
        transport = ScriptedOpenCodeTransport([step])
        async with httpx.AsyncClient(
            transport=transport, base_url="http://opencode.invalid"
        ) as client:
            with pytest.raises(httpx.ReadTimeout, match="outcome unknown"):
                await client.post(step["request"]["path"], json=step["request"]["json"])
        transport.assert_finished()
        assert len(transport.requests) == 1

    asyncio.run(exercise())
