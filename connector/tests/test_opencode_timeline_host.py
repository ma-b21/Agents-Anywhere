from __future__ import annotations

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest
from test_opencode_timeline import tool
from test_opencode_timeline_parts import prepare, projection, setup

from connector.runtime_protocol import RuntimeInstanceSpec, timeline_content_hash
from connector.runtime_protocol.ingest_receipt import IngestReceiptProtocolError
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.timeline_batches import plan_message_batches
from connector.server.runtime_host import ConnectorRuntimeHost
from connector.server.runtime_rpc_payloads import (
    opencode_timeline_payload_without_turn_data,
    server_payload_without_turn_data,
)

INPUT = {
    "turnId": "argument",
    "nested": [{"turn_id": "nested", "keep": 1}],
    "content": {"turnId": "ordinary data"},
}


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_real_scoped_host_preserves_tool_arguments_hash_and_frozen_input(
    tmp_path, method
):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        native = tool(tool_id="tool_a")
        native["state"]["input"] = copy.deepcopy(INPUT)
        value = prepare(ledger, args, projection(args, [native]))
        planned = plan_message_batches(value, **args)[0]
        notification = planned.notifications()[0]
        item = notification["params"]["items"][1]
        expected = copy.deepcopy(item["content"])
        expected_hash = item["contentHash"]
        if method == "timeline.itemUpsert":
            notification["method"] = method
            notification["params"].pop("items")
            notification["params"]["item"] = item
        notification["params"].update(
            turnId="runtime-turn",
            metadata={"content": {"turn_id": "not item content", "keep": 1}},
        )
        item["turnId"] = "runtime-turn"
        item["source"]["turn_id"] = "runtime-turn"
        item["metadata"] = {"content": {"turnId": "not item content", "keep": 2}}
        entered, release, seen = asyncio.Event(), asyncio.Event(), []

        async def strict(notifications):
            entered.set()
            await release.wait()
            seen.extend(copy.deepcopy(notifications))
            notifications[0]["method"] = "mutated callback"
            return {"accepted": 1, "rejected": []}

        legacy, notifier = AsyncMock(), AsyncMock()
        base = ConnectorRuntimeHost(
            "conn_test",
            notifier,
            AsyncMock(),
            ingest_notifications=legacy,
            strict_ingest_notifications=strict,
        )
        host = RuntimeInstanceHost(
            base, RuntimeInstanceSpec("rti_parts", "opencode", "Open")
        )
        task = asyncio.create_task(
            host.publish_runtime_notifications_strict("opencode", [notification])
        )
        await asyncio.wait_for(entered.wait(), 5)
        item["content"]["input"]["turnId"] = "changed caller"
        release.set()
        receipts = await task
        assert receipts[0].accepted and receipts[0].method == method
        actual_params = seen[0]["params"]
        actual = (
            actual_params["item"]
            if method == "timeline.itemUpsert"
            else actual_params["items"][1]
        )
        assert actual["content"] == expected and actual["content"]["input"] == INPUT
        assert actual["contentHash"] == expected_hash
        assert actual["contentHash"] == timeline_content_hash(
            actual["type"], actual["status"], actual["role"], actual["content"]
        )
        assert "turnId" not in actual_params and "turnId" not in actual
        assert "turn_id" not in actual["source"]
        assert actual_params["metadata"] == {"content": {"keep": 1}}
        assert actual["metadata"] == {"content": {"keep": 2}}
        legacy.assert_not_awaited()
        notifier.assert_not_awaited()
        assert planned.payload != b"" and b"changed caller" not in planned.payload

    asyncio.run(run())


@pytest.mark.parametrize(
    "content", [None, "turnId is text", 123, [{"turnId": "data"}], INPUT]
)
@pytest.mark.parametrize("key", ["item", "items"])
def test_cleaner_only_preserves_recognized_content_path_and_detaches(content, key):
    item = {
        "content": copy.deepcopy(content),
        "turnId": "control",
        "source": {"turn_id": "control"},
    }
    params = {
        key: item if key == "item" else [item],
        "turn_id": "control",
        "other": {"content": {"turnId": "not opaque", "keep": 1}},
    }
    original = copy.deepcopy(params)
    result = opencode_timeline_payload_without_turn_data(params, items_key=key)
    actual = result[key] if key == "item" else result[key][0]
    assert actual == {"content": content, "source": {}}
    assert result["other"] == {"content": {"keep": 1}}
    assert "turn_id" not in result and params == original
    if isinstance(content, dict):
        actual["content"]["extra"] = 1
        assert params == original
    assert server_payload_without_turn_data({"content": INPUT}) == {
        "content": {"nested": [{"keep": 1}], "content": {}}
    }


@pytest.mark.parametrize(
    "params,key,expected",
    [
        ({}, "item", {}),
        ({"item": {"turnId": "control"}}, "item", {"item": {}}),
        ({"items": [None, {"turn_id": "control"}]}, "items", {"items": [None, {}]}),
        (
            {"items": {"content": {"turnId": "malformed"}}},
            "items",
            {"items": {"content": {}}},
        ),
    ],
)
def test_cleaner_does_not_invent_missing_content_or_normalize_bad_items(
    params, key, expected
):
    assert (
        opencode_timeline_payload_without_turn_data(params, items_key=key) == expected
    )


def test_strict_host_still_rejects_cycles_and_oversize_before_callback():
    async def run():
        callback = AsyncMock(return_value={"accepted": 1, "rejected": []})
        base = ConnectorRuntimeHost(
            "conn_test", AsyncMock(), AsyncMock(), strict_ingest_notifications=callback
        )
        cyclic = {}
        cyclic["self"] = cyclic
        for content in (cyclic, {"text": "x" * (512 * 1024)}):
            with pytest.raises(IngestReceiptProtocolError):
                await base.publish_runtime_notifications_strict(
                    "opencode",
                    [
                        {
                            "method": "timeline.itemUpsert",
                            "params": {"item": {"content": content}},
                        }
                    ],
                )
        callback.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("runtime", ["codex", "claude", "opencode"])
def test_legacy_channel_and_non_timeline_strict_cleaning_are_unchanged(runtime):
    async def run():
        legacy = AsyncMock()
        strict = AsyncMock(return_value={"accepted": 1, "rejected": []})
        base = ConnectorRuntimeHost(
            "conn_test",
            AsyncMock(),
            AsyncMock(),
            ingest_notifications=legacy,
            strict_ingest_notifications=strict,
        )
        notification = {
            "method": "timeline.itemUpsert",
            "params": {"item": {"content": copy.deepcopy(INPUT)}},
        }
        await base.publish_runtime_notifications(runtime, [notification])
        actual = legacy.await_args.args[0][0]["params"]["item"]["content"]
        assert actual == {"nested": [{"keep": 1}], "content": {}}
        if runtime == "opencode":
            await base.publish_runtime_notifications_strict(
                runtime,
                [
                    {
                        "method": "session.state.updated",
                        "params": {"content": copy.deepcopy(INPUT)},
                    }
                ],
            )
            assert strict.await_args.args[0][0]["params"]["content"] == actual

    asyncio.run(run())
