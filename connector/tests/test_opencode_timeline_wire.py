from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace

import pytest
from test_opencode_identity import MemoryKV, admitted
from test_opencode_timeline import message, tool

from connector.runtime_protocol import timeline_content_hash
from connector.runtime_protocol.ingest_receipt import strict_ingest_request
from connector.runtimes.opencode import timeline_wire as wire_module
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import MAX_SAFE_INTEGER, SourceIdentityError
from connector.runtimes.opencode.timeline import (
    MAX_ITEM_CONTENT_BYTES,
    project_native_message,
)
from connector.runtimes.opencode.timeline_index import MAX_ORDER_SEQ
from connector.runtimes.opencode.timeline_wire import (
    PROJECTION_CONTENT_KEY,
    canonical_timeline_item,
)
from connector.server.runtime_host import _timeline_item_payload


async def setup(value=None):
    identity, source, _ = await admitted(MemoryKV())
    args = {
        "native_session_id": "ses_fixture_a",
        "identity": identity,
        "source": source,
        "runtime_id": "rti_fixture",
    }
    projection = project_native_message(
        value or message(), **args, first_order_seq=0, revision=1
    )
    return args, projection


def canonical(args, item):
    return canonical_timeline_item(item, **args)


def notification(item):
    return {
        "method": "timeline.itemUpsert",
        "params": {
            "runtime": "opencode",
            "runtimeId": "rti_fixture",
            "sessionId": item.session_id,
            "externalSessionId": "ses_fixture_a",
            "item": _timeline_item_payload(item),
        },
    }


def test_hidden_failed_and_restored_root_keep_identity_and_visible_intent():
    async def run():
        args, projected = await setup()
        root = projected.items[0]
        hidden = canonical(args, root)
        assert (
            hidden.status == "done"
            and hidden.content[PROJECTION_CONTENT_KEY]["hidden"] is True
        )
        failed_value = {
            "id": "msg_fixture",
            "type": "assistant",
            "time": {"created": 1},
            "content": [],
            "error": {"message": "synthetic-secret"},
        }
        roots = []
        for revision, error in ((1, True), (2, False)):
            value = copy.deepcopy(failed_value)
            if not error:
                del value["error"]
            item = project_native_message(
                value, **args, first_order_seq=0, revision=revision
            ).items[0]
            roots.append(canonical(args, item))
        assert roots[0].id == roots[1].id
        assert roots[0].status == "failed" and roots[1].status == "done"
        assert not roots[0].content[PROJECTION_CONTENT_KEY]["hidden"]
        assert roots[1].content[PROJECTION_CONTENT_KEY]["hidden"]
        assert "synthetic-secret" not in json.dumps(_timeline_item_payload(roots[0]))

    asyncio.run(run())


def test_mixed_streaming_parts_are_accepted_canonical_statuses():
    async def run():
        value = {
            "id": "msg_stream",
            "type": "assistant",
            "time": {"created": 1},
            "content": [
                {"type": "reasoning", "text": "Thinking"},
                tool("streaming"),
                {"type": "text", "text": "Answer"},
                tool("running", "tool_running"),
            ],
        }
        args, projected = await setup(value)
        items = [canonical(args, item) for item in projected.items]
        assert [item.status for item in items] == [
            "done",
            "running",
            "running",
            "running",
            "running",
        ]
        for before, item in zip(projected.items, items, strict=True):
            assert (item.id, item.order_seq, item.revision) == (
                before.id,
                before.order_seq,
                before.revision,
            )
            assert item.content_hash == timeline_content_hash(
                item.type, item.status, item.role, item.content
            )
            assert item.metadata == {} and item.turn_id is None
            payload = _timeline_item_payload(item)
            assert payload["source"]["runtimeId"] == "rti_fixture"
            assert payload["source"]["itemId"] == "msg_stream"
            assert json.loads(payload["source"]["derivedKey"]) == [
                before.source["partKind"],
                before.source["partKey"],
            ]
            strict_ingest_request([notification(item)])

    asyncio.run(run())


@pytest.mark.parametrize(
    "gap",
    [
        "oversized_item",
        "oversized_tool_output",
        "native_tool_attachment",
        "oversized_part_count",
        "unsupported_part_type",
        "oversized_message",
        "native_attachments",
        "oversized_attachment_count",
        "unsupported_message_type",
    ],
)
def test_partial_flags_survive_host_mapping_and_have_visible_fallback(gap):
    async def run():
        args, result = await setup(message("messages.first"))
        item = replace(
            result.items[0],
            content={"kind": "markdown", "text": ""},
            metadata={
                "sourceGeneration": args["source"].generation,
                "projectionPartial": True,
                "projectionGap": gap,
                "private": "synthetic-secret",
            },
        )
        value = canonical(args, item)
        wire = strict_ingest_request([notification(value)])["notifications"][0][
            "params"
        ]["item"]
        flags = wire["content"][PROJECTION_CONTENT_KEY]
        assert flags == {
            "version": 1,
            "sourceGeneration": args["source"].generation,
            "hidden": False,
            "partial": True,
            "gap": gap,
        }
        assert wire["content"]["text"]
        assert "synthetic-secret" not in json.dumps(wire)

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        {"session_id": "another"},
        {"id": "another"},
        {"turn_id": "fabricated"},
        {"order_seq": True},
        {"order_seq": -1},
        {"order_seq": MAX_ORDER_SEQ + 1},
        {"revision": True},
        {"revision": 0},
        {"revision": MAX_SAFE_INTEGER + 1},
        {"type": "turn.end"},
        {"status": "completed"},
        {"status": []},
        {"role": None},
        {"role": "tool"},
        {"type": "tool"},
        {"content": {PROJECTION_CONTENT_KEY: {"hidden": True}}},
        {"content": {"text": float("nan")}},
        {"content": {"text": "\ud800"}},
        {"content": {"text": "a" * (MAX_ITEM_CONTENT_BYTES + 1)}},
    ],
)
def test_invalid_internal_projection_is_rejected_safely(changes):
    async def run():
        args, result = await setup()
        item = replace(result.items[1], **changes)
        with pytest.raises(OpenCodeProtocolError) as caught:
            canonical(args, item)
        assert caught.value.__context__ is None and caught.value.__cause__ is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("source", "runtime", "codex"),
        ("source", "runtimeId", "other"),
        ("source", "sessionId", "ses_other"),
        ("source", "messageId", "msg_other"),
        ("source", "partKind", "other"),
        ("source", "partKey", True),
        ("metadata", "sourceGeneration", "other"),
        ("metadata", "projectionPartial", 0),
        ("metadata", "projectionGap", "synthetic-secret"),
    ],
)
def test_wrong_source_or_metadata_cannot_cross_canonical_scope(section, key, value):
    async def run():
        args, result = await setup()
        item = result.items[1]
        item = replace(item, **{section: {**getattr(item, section), key: value}})
        with pytest.raises(OpenCodeProtocolError):
            canonical(args, item)

    asyncio.run(run())


def test_hidden_is_only_an_empty_nonpartial_assistant_root():
    async def run():
        args, result = await setup()
        root = result.items[0]
        for item in (
            replace(root, content={"kind": "runtime", "text": "secret"}),
            replace(root, type="message"),
            replace(root, role="assistant"),
            replace(
                root,
                metadata={
                    **root.metadata,
                    "projectionPartial": True,
                    "projectionGap": "oversized_item",
                },
            ),
            replace(result.items[1], status="hidden"),
        ):
            with pytest.raises(OpenCodeProtocolError):
                canonical(args, item)

    asyncio.run(run())


def test_no_native_metadata_leaks_and_detached_content_cannot_be_mutated():
    async def run():
        args, result = await setup()
        item = replace(
            result.items[1],
            source={**result.items[1].source, "private": "synthetic-secret"},
            metadata={**result.items[1].metadata, "private": "synthetic-secret"},
        )
        value = canonical(args, item)
        frozen = strict_ingest_request([notification(value)])
        item.content["text"] = "changed input"
        value.content["text"] = "changed canonical"
        wire = frozen["notifications"][0]["params"]["item"]
        assert wire["content"]["text"] not in ("changed input", "changed canonical")
        assert "synthetic-secret" not in json.dumps(wire)
        assert set(wire) == {
            "id",
            "sessionId",
            "type",
            "status",
            "role",
            "content",
            "source",
            "orderSeq",
            "revision",
            "contentHash",
        }

    asyncio.run(run())


def test_source_fence_and_runtime_budget_are_not_bypassed():
    async def run():
        args, result = await setup()
        with pytest.raises(OpenCodeProtocolError):
            canonical_timeline_item(
                result.items[1], **{**args, "runtime_id": "x" * 129}
            )
        args["identity"].fence()
        with pytest.raises(SourceIdentityError):
            canonical(args, result.items[1])

    asyncio.run(run())


def test_canonical_hash_changes_for_visibility_and_partial_semantics():
    async def run():
        args, result = await setup()
        plain = canonical(args, result.items[1])
        partial = canonical(
            args,
            replace(
                result.items[1],
                metadata={
                    **result.items[1].metadata,
                    "projectionPartial": True,
                    "projectionGap": "oversized_message",
                },
            ),
        )
        assert plain.content_hash != partial.content_hash
        assert plain.id == partial.id
        assert (
            canonical(args, replace(result.items[1], content_hash="ignored")) == plain
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "user",
        "system",
        "synthetic",
        "skill",
        "idle",
        "compaction",
        "agent-switched",
        "model-switched",
        "location-switched",
    ],
)
def test_all_nonassistant_message_roots_use_supported_canonical_fields(kind):
    async def run():
        value = {
            "id": "msg_case",
            "type": kind,
            "time": {"created": 1},
            "text": "Body",
            "outcome": "succeeded",
            "status": "completed",
            "summary": "Summary",
        }
        args, result = await setup(value)
        item = canonical(args, result.items[0])
        payload = strict_ingest_request([notification(item)])["notifications"][0][
            "params"
        ]["item"]
        assert (
            payload["status"] == "done"
            and not payload["content"][PROJECTION_CONTENT_KEY]["hidden"]
        )
        assert payload["role"] == ("user" if kind == "user" else "system")

    asyncio.run(run())


@pytest.mark.parametrize(
    "metadata",
    [
        {"projectionPartial": True},
        {"projectionPartial": True, "projectionGap": "synthetic-secret"},
        {"projectionPartial": 1, "projectionGap": "oversized_item"},
        {"projectionPartial": False, "projectionGap": "oversized_item"},
    ],
)
def test_invalid_partial_gap_combinations_are_rejected(metadata):
    async def run():
        args, result = await setup()
        item = replace(
            result.items[1],
            metadata={"sourceGeneration": args["source"].generation, **metadata},
        )
        with pytest.raises(OpenCodeProtocolError):
            canonical(args, item)

    asyncio.run(run())


def test_complete_canonical_item_budget_is_rechecked_and_failure_is_safe(monkeypatch):
    async def run():
        args, result = await setup()
        original = wire_module._copy_content
        limits = []

        def budget(value, **kwargs):
            limits.append(kwargs.get("limit", MAX_ITEM_CONTENT_BYTES))
            if "limit" in kwargs:
                assert value["content"][PROJECTION_CONTENT_KEY]["version"] == 1
                raise wire_module._TooLarge()
            return original(value, **kwargs)

        monkeypatch.setattr(wire_module, "_copy_content", budget)
        with pytest.raises(OpenCodeProtocolError) as caught:
            canonical(args, result.items[1])
        assert limits == [MAX_ITEM_CONTENT_BYTES, 128 * 1024]
        assert caught.value.__context__ is None

    asyncio.run(run())
