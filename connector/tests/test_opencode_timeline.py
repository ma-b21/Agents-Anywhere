from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import asdict

import pytest
from test_opencode_client import fixture
from test_opencode_identity import MemoryKV, admitted

from connector.runtime_protocol import timeline_content_hash
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.timeline import (
    MAX_ITEM_CONTENT_BYTES,
    MAX_MESSAGE_PARTS,
    MAX_PROJECTED_MESSAGE_BYTES,
    message_item_id,
    project_native_message,
)


def message(name="messages.last"):
    return fixture(name)["response"]["json"]["data"][0]


def tool(status="completed", tool_id="tool_fixture"):
    state = {
        "status": status,
        "input": "{" if status == "streaming" else {"path": "示例.txt"},
    }
    if status == "running":
        state["metadata"] = {"private": "synthetic-secret"}
    if status == "completed":
        state["content"] = [{"type": "text", "text": "Tool output"}]
    if status == "error":
        state["error"] = {
            "type": "FixtureError",
            "message": "synthetic-secret",
            "response": {"body": "synthetic-secret"},
        }
    return {
        "type": "tool",
        "id": tool_id,
        "name": "fixture-tool",
        "state": state,
        "time": {"created": 1},
        "native": {"private": "synthetic-secret"},
    }


def project(value, *, first_order_seq=100, revision=1):
    async def run():
        identity, source, _ = await admitted(MemoryKV())
        return project_native_message(
            value,
            native_session_id="ses_fixture_a",
            identity=identity,
            source=source,
            runtime_id="rti_fixture",
            first_order_seq=first_order_seq,
            revision=revision,
        )

    return asyncio.run(run())


def assert_valid(result):
    ids = []
    for item in result.items:
        ids.append(item.id)
        assert item.content_hash == timeline_content_hash(
            item.type, item.status, item.role, item.content
        )
        assert item.turn_id is None
        assert item.source["runtime"] == "opencode"
        assert item.source["runtimeId"] == "rti_fixture"
        assert len(json.dumps(asdict(item), ensure_ascii=False).encode()) < 128 * 1024
    assert len(ids) == len(set(ids))
    assert (
        len(
            json.dumps(
                [asdict(item) for item in result.items],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        )
        < MAX_PROJECTED_MESSAGE_BYTES
    )


def test_pinned_user_and_assistant_shapes_project_to_canonical_items():
    user = project(message("messages.first"))
    assert user.complete and len(user.items) == 1
    assert user.items[0].role == "user"
    assert user.items[0].content["text"] == "Synthetic message"
    assistant = project(message())
    assert assistant.complete and len(assistant.items) == 2
    assert assistant.items[0].status == "hidden"
    assert (
        assistant.items[1].type == "message" and assistant.items[1].role == "assistant"
    )
    assert assistant.items[1].status == "done"
    assert assistant.next_order_seq == 102
    assert_valid(user)
    assert_valid(assistant)


def test_mixed_parts_count_text_and_reasoning_independently_not_global_index():
    value = message()
    value["content"] = [
        {"type": "reasoning", "text": "R0"},
        tool(),
        {"type": "text", "text": "T0"},
        {"type": "reasoning", "text": "R1"},
        {"type": "text", "text": "T1"},
    ]
    result = project(value)
    assert [
        (item.source["partKind"], item.source["partKey"]) for item in result.items
    ] == [
        ("message", 0),
        ("reasoning", 0),
        ("tool", "tool_fixture"),
        ("text", 0),
        ("reasoning", 1),
        ("text", 1),
    ]
    for item in result.items:
        assert item.id == message_item_id(
            item.session_id,
            value["id"],
            item.source["partKind"],
            item.source["partKey"],
        )
    assert result.complete
    assert_valid(result)


def test_content_and_revision_change_never_changes_identity_or_deduplicates_text():
    async def run():
        identity, source, _ = await admitted(MemoryKV())
        kwargs = {
            "native_session_id": "ses_fixture_a",
            "identity": identity,
            "source": source,
            "runtime_id": "rti_fixture",
            "first_order_seq": 50,
        }
        value = message()
        first = project_native_message(value, revision=1, **kwargs)
        value["content"][0]["text"] += " appended"
        second = project_native_message(value, revision=2, **kwargs)
        assert first.items[1].id == second.items[1].id
        assert first.items[1].content_hash != second.items[1].content_hash
        assert second.items[1].revision == 2 and second.items[1].order_seq == 51
        value["id"] += "_different"
        third = project_native_message(value, revision=1, **kwargs)
        assert third.items[1].id != second.items[1].id
        kwargs["native_session_id"] = "ses_other"
        fourth = project_native_message(value, revision=1, **kwargs)
        assert fourth.items[1].id != third.items[1].id
        identity.fence()
        with pytest.raises(SourceIdentityError):
            project_native_message(value, revision=3, **kwargs)

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,expected",
    [
        ("streaming", "inProgress"),
        ("running", "running"),
        ("completed", "done"),
        ("error", "failed"),
    ],
)
def test_tool_lifecycle_has_canonical_status_and_no_native_metadata_or_error_body(
    status, expected
):
    value = message()
    value["metadata"] = {"private": "synthetic-secret"}
    value["native"] = {"private": "synthetic-secret"}
    value["content"] = [tool(status)]
    result = project(value)
    assert result.complete
    assert result.items[1].type == "tool" and result.items[1].status == expected
    assert "synthetic-secret" not in repr(result)
    assert_valid(result)


def test_tool_identity_uses_native_id_not_position():
    async def run():
        identity, source, _ = await admitted(MemoryKV())
        kwargs = {
            "native_session_id": "ses_fixture_a",
            "identity": identity,
            "source": source,
            "runtime_id": "rti_fixture",
            "first_order_seq": 0,
            "revision": 1,
        }
        value = message()
        value["content"] = [tool()]
        first = project_native_message(value, **kwargs)
        value["content"].insert(0, {"type": "reasoning", "text": "Inserted"})
        second = project_native_message(value, **kwargs)
        assert first.items[1].id == second.items[2].id

    asyncio.run(run())


def test_duplicate_tool_id_in_schema_valid_legacy_history_is_not_silently_merged():
    value = message()
    value["content"] = [tool(), tool()]
    with pytest.raises(OpenCodeProtocolError):
        project(value)


def test_reasoning_completion_does_not_complete_later_text_or_session():
    value = message()
    value["time"].pop("completed")
    value["content"] = [
        {
            "type": "reasoning",
            "text": "Done thinking",
            "time": {"created": 1, "completed": 2},
        },
        {"type": "text", "text": "Still writing"},
    ]
    result = project(value)
    assert result.items[1].status == "done"
    assert result.items[2].status == "inProgress"
    assert all(item.type not in ("turn.start", "turn.end") for item in result.items)


def test_streamed_response_finishes_text_and_reasoning_but_not_running_tools():
    value = message()
    value["time"].pop("completed")
    value["time"]["streamed"] = 0
    value["content"] = [
        {"type": "text", "text": "Text finished"},
        {"type": "reasoning", "text": "Thought finished"},
        tool("running"),
    ]
    result = project(value)
    assert result.complete
    assert [item.status for item in result.items] == [
        "hidden",
        "done",
        "done",
        "running",
    ]
    assert all(item.type not in ("turn.start", "turn.end") for item in result.items)


@pytest.mark.parametrize("streamed", [True, None, float("nan"), -1])
def test_invalid_streamed_timestamp_is_not_treated_as_a_completion_fact(streamed):
    value = message()
    value["time"]["streamed"] = streamed
    with pytest.raises(OpenCodeProtocolError):
        project(value)


def test_assistant_failure_root_is_reconciled_to_hidden_after_retry():
    async def run():
        identity, source, _ = await admitted(MemoryKV())
        kwargs = {
            "native_session_id": "ses_fixture_a",
            "identity": identity,
            "source": source,
            "runtime_id": "rti_fixture",
            "first_order_seq": 0,
        }
        value = message()
        value["error"] = {"type": "FixtureError", "message": "synthetic-secret"}
        failed = project_native_message(value, revision=1, **kwargs)
        assert failed.items[0].status == "failed"
        value.pop("error")
        recovered = project_native_message(value, revision=2, **kwargs)
        assert recovered.items[0].status == "hidden"
        assert recovered.items[0].id == failed.items[0].id
        assert "synthetic-secret" not in repr(failed)

    asyncio.run(run())


def test_attachment_only_message_exports_descriptors_not_data_uri_or_source_paths():
    value = message("messages.first")
    value["text"] = ""
    value["files"] = [
        {
            "name": "示例.txt",
            "mime": "text/plain",
            "data": "synthetic-secret",
            "source": {"path": "synthetic-secret"},
        }
    ]
    result = project(value)
    assert not result.complete
    assert result.items[0].content["text"] == ""
    assert result.items[0].content["attachments"] == [
        {"name": "示例.txt", "mediaType": "text/plain", "unavailable": True}
    ]
    assert "synthetic-secret" not in repr(result)
    assert_valid(result)


@pytest.mark.parametrize("count", [128, 129])
def test_attachment_descriptor_count_boundary_preserves_a_visible_partial(count):
    value = message("messages.first")
    value["text"] = ""
    value["files"] = [
        {"name": "示例.txt", "mime": "text/plain", "data": "synthetic-secret"}
    ] * count
    result = project(value)
    assert not result.complete
    item = result.items[0]
    assert item.metadata["projectionPartial"] is True
    if count == 128:
        assert len(item.content["attachments"]) == 128
    else:
        assert item.metadata["projectionGap"] == "oversized_attachment_count"
        assert "attachments" not in item.content and item.content["text"]
    assert "synthetic-secret" not in repr(result)
    assert_valid(result)


def test_tool_file_uri_is_not_followed_or_transmitted():
    value = message()
    part = tool()
    part["state"]["content"] = [
        {
            "type": "file",
            "uri": "https://synthetic-secret.invalid/file",
            "mime": "image/png",
        }
    ]
    value["content"] = [part]
    result = project(value)
    assert not result.complete and "synthetic-secret" not in repr(result)


@pytest.mark.parametrize("part_type", ["text", "reasoning", "tool"])
def test_single_oversized_item_has_explicit_partial_same_stable_id(part_type):
    value = message()
    if part_type == "tool":
        part = tool("running")
        part["state"]["input"] = {"huge": "中" * MAX_ITEM_CONTENT_BYTES}
    else:
        part = {"type": part_type, "text": "中" * MAX_ITEM_CONTENT_BYTES}
    value["content"] = [part]
    result = project(value)
    assert not result.complete
    assert result.items[1].metadata["projectionGap"] == "oversized_item"
    assert_valid(result)


def test_oversized_aggregate_has_one_root_gap_and_bounded_total_without_duplicate_ids():
    value = message()
    value["content"] = [
        {"type": "text", "text": "x" * (MAX_ITEM_CONTENT_BYTES - 1024)}
        for _ in range(64)
    ]
    result = project(value)
    assert not result.complete and len(result.items) < 64
    assert result.items[0].metadata["projectionGap"] == "oversized_message"
    assert_valid(result)


def test_part_count_limit_does_not_claim_complete_or_scan_unbounded_parts():
    value = message()
    value["content"] = [{"type": "text", "text": "x"}] * (MAX_MESSAGE_PARTS + 1)
    result = project(value)
    assert len(result.items) == 1 and not result.complete
    assert result.items[0].metadata["projectionGap"] == "oversized_part_count"


def test_unsupported_part_and_message_are_safe_partial_not_raw_json():
    value = message()
    value["content"] = [{"type": "future-part", "secret": "synthetic-secret"}]
    result = project(value)
    assert not result.complete
    assert "synthetic-secret" not in repr(result)
    assert_valid(result)
    value["type"] = "future-message"
    result = project(value)
    assert not result.complete
    assert_valid(result)


@pytest.mark.parametrize(
    "kind",
    [
        "system",
        "synthetic",
        "skill",
        "idle",
        "agent-switched",
        "model-switched",
        "location-switched",
        "compaction",
    ],
)
def test_other_known_messages_do_not_manufacture_session_execution_events(kind):
    value = {
        "id": "msg_other",
        "type": kind,
        "time": {"created": 0},
        "text": "Native text",
        "outcome": "failed",
        "status": "completed",
        "summary": "Compacted",
    }
    result = project(value)
    assert result.complete
    assert result.items[0].type == "system"
    assert result.items[0].turn_id is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update(id="not-a-message"),
        lambda value: value.update(time={"created": True}),
        lambda value: value.update(content={}),
        lambda value: value.update(content=[None]),
        lambda value: value.update(content=[{"type": "text", "text": 123}]),
        lambda value: value.update(content=[{"type": "text", "text": "\ud800"}]),
        lambda value: value.update(error="synthetic-secret"),
        lambda value: value.update(
            content=[{**tool(), "state": {"status": "unknown"}}]
        ),
    ],
)
def test_malformed_used_fields_are_sanitized_without_original_exception_context(mutate):
    value = message()
    mutate(value)
    with pytest.raises(OpenCodeProtocolError) as caught:
        project(value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert "synthetic-secret" not in str(caught.value)


def test_projection_detaches_tool_inputs_and_does_not_mutate_native_history():
    value = message()
    value["content"] = [tool()]
    before = copy.deepcopy(value)
    result = project(value)
    assert value == before
    value["content"][0]["state"]["input"]["path"] = "Changed"
    assert result.items[1].content["input"]["path"] == "示例.txt"


@pytest.mark.parametrize(
    "bad_input", [{"number": float("nan")}, {1: "invalid JSON key"}]
)
def test_malformed_tool_input_json_has_no_original_exception_chain(bad_input):
    value = message()
    part = tool("running")
    part["state"]["input"] = bad_input
    value["content"] = [part]
    with pytest.raises(OpenCodeProtocolError) as caught:
        project(value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None


def test_deep_or_cyclic_tool_input_is_rejected_with_fixed_error():
    data = {}
    data["cycle"] = data
    value = message()
    part = tool("running")
    part["state"]["input"] = data
    value["content"] = [part]
    with pytest.raises(OpenCodeProtocolError) as caught:
        project(value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None


def test_tool_json_node_and_text_output_budgets_degrade_explicitly():
    value = message()
    part = tool("running")
    part["state"]["input"] = {"nodes": [0] * 65536}
    value["content"] = [part]
    result = project(value)
    assert not result.complete
    assert result.items[1].metadata["projectionGap"] == "oversized_item"
    part = tool()
    part["state"]["content"] = [
        {"type": "text", "text": "x" * (MAX_ITEM_CONTENT_BYTES + 1)}
    ]
    value["content"] = [part]
    result = project(value)
    assert not result.complete
    assert result.items[1].metadata["projectionGap"] == "oversized_tool_output"
    assert_valid(result)


@pytest.mark.parametrize(
    "kind,key", [("message", False), ("text", True), ("tool", 1), ("future", 0)]
)
def test_identity_helper_rejects_ambiguous_or_unknown_part_keys(kind, key):
    with pytest.raises(OpenCodeProtocolError):
        message_item_id("opencode-fixture", "msg_fixture", kind, key)


@pytest.mark.parametrize(
    "sequence,revision", [(True, 1), (-1, 1), (0, False), (0, 0), (2**53, 1)]
)
def test_order_revision_parameters_cannot_exceed_safe_integer_contract(
    sequence, revision
):
    with pytest.raises(OpenCodeProtocolError):
        project(message(), first_order_seq=sequence, revision=revision)
