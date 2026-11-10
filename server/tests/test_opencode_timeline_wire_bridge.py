"""Exercise the real Connector adapter against the real Server ingest boundary."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from runtime_fixtures import describe_inventory
from test_backend_mvp import create_connector_and_session, make_client
from test_opencode_session_identity import RUNTIME_ID, upsert
from test_opencode_timeline_ingest import store as store  # noqa: PLC0414 -- pytest fixture re-export

from agent_server.core.models import TimelineItemIn
from agent_server.core.opencode_timeline import OpenCodeTimelineError, validate_batch
from agent_server.infra.repositories import device_runtimes as runtime_repository
from agent_server.infra.repositories.facade import Store
from agent_server.services.connector_notifications import (
    ConnectorNotificationService,
    TimelineNotificationHandler,
)

_CONNECTOR_SCRIPT = r"""
import asyncio, copy, hashlib, json, tempfile
from pathlib import Path
from unittest.mock import AsyncMock
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.identity import SourceIdentityError, SourceIdentityStore, SourceTarget
from connector.runtimes.opencode.timeline import project_native_message
from connector.runtimes.opencode.timeline_wire import canonical_timeline_item
from connector.runtimes.opencode.timeline_index import TimelineIndex
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_missing import MissingMessageLedger
from connector.runtimes.opencode.timeline_missing_delivery import plan_missing_batches
from connector.runtimes.opencode.timeline_index import MESSAGE_SLOT_WIDTH
from connector.runtimes.opencode.timeline_batches import plan_message_batches
from connector.server.runtime_host import ConnectorRuntimeHost, _timeline_item_payload

class KV:
    def __init__(self): self.values = {}
    def get(self, key): return copy.deepcopy(self.values.get(key))
    def set(self, key, value): self.values[key] = copy.deepcopy(value)

async def run():
    kv = KV()
    identity = SourceIdentityStore(kv, owner="conn_a/rti_open")
    target = SourceTarget("isolated-bridge", ("isolated", 1, "http://127.0.0.1:43212", "2.2.5"))
    async def never(_): raise AssertionError("no native requests are allowed")
    try:
        await identity.calibrate(target, never)
    except SourceIdentityError as error:
        token = error.challenge_token
    source = await identity.calibrate(target, never, decision="new", confirmation=token)
    args = dict(identity=identity, source=source, native_session_id="ses_bridge", runtime_id="rti_open")
    native = dict(id="msg_bridge", type="assistant", time={"created":1}, content=[])
    values = {
        "failed": ({**native, "error":{"message":"synthetic-secret"}}, 1),
        "restored": (native, 2),
        "streaming": ({**native, "content":[{"type":"text", "text":"Streaming"}]}, 1),
        "partial": ({**native, "content":[{"type":"unsupported"}]}, 2),
    }
    result = {}
    for name, (value, revision) in values.items():
        projection = project_native_message(value, **args, first_order_seq=0, revision=revision)
        result[name] = [_timeline_item_payload(canonical_timeline_item(item, **args)) for item in projection.items]
    with tempfile.TemporaryDirectory(prefix="parts-bridge-") as directory:
        index = TimelineIndex(kv, identity, Path(directory)/"index.sqlite")
        index.initialize(source)
        scan = index.begin_layout(source, "ses_bridge")
        index.append_layout_page(source, scan, ["msg_bridge"])
        index.finish_layout(source, scan, complete=True)
        ledger = PartLedger(index, runtime_id="rti_open")
        def tool(tool_id):
            return dict(type="tool", id=tool_id, name="fixture", time={"created":1},
                        state={"status":"completed", "input":{"turnId":"argument","nested":[{"turn_id":"nested","keep":1}]}, "content":[{"type":"text", "text":"output"}]})
        for name, parts in (("ledger_initial", [tool("tool_a"), tool("tool_b")]),
                            ("ledger_removed", [tool("tool_b")]),
                            ("ledger_restored", [tool("tool_a"), tool("tool_b")])):
            projection = project_native_message({**native, "content":parts}, **args, first_order_seq=0, revision=1)
            prepared = ledger.prepare_message(source, "ses_bridge", "msg_bridge", projection)
            result[name] = [_timeline_item_payload(item) for item in prepared.items]
        scan = index.begin_layout(source, "ses_bridge")
        missing_layout = index.finish_layout(source, scan, complete=True)
        index.missing_message_page(source, "ses_bridge", missing_layout)
        missing = MissingMessageLedger(index, runtime_id="rti_open").prepare(
            source, "ses_bridge", missing_layout, hashlib.sha256(b"msg_bridge").hexdigest())
        result["whole_missing"] = [_timeline_item_payload(item) for item in missing.items]
        scan = index.begin_layout(source, "ses_bridge")
        index.append_layout_page(source, scan, ["msg_bridge"])
        index.finish_layout(source, scan, complete=True)
        projection = project_native_message({**native, "content":[tool("tool_a"), tool("tool_b")]}, **args, first_order_seq=0, revision=1)
        returned = ledger.prepare_message(source, "ses_bridge", "msg_bridge", projection)
        result["whole_returned"] = [_timeline_item_payload(item) for item in returned.items]
        parts = [{"type":"text", "text":"small"} for _ in range(201)]
        parts += [{"type":"text", "text":"汉字\"\\\n" * 6500} for _ in range(8)]
        projection = project_native_message({**native, "content":parts}, **args, first_order_seq=0, revision=1)
        prepared = ledger.prepare_message(source, "ses_bridge", "msg_bridge", projection)
        batches = plan_message_batches(prepared, **args)
        planned = [json.loads(batch.payload) for batch in batches]
        mappings = [[[dict(id=item.item_id, revision=item.revision, digest=item.digest) for item in unit] for unit in batch.units] for batch in batches]
        # Synthetic owned hash facts cover the full durable block, including
        # historical slots not present in the latest native projection.
        native_hash = hashlib.sha256(b"msg_bridge").hexdigest()
        def fill(conn, head):
            tail = conn.execute("SELECT MAX(slot) FROM parts").fetchone()[0]
            conn.executemany("INSERT INTO parts VALUES(?,?,?,?,?,?,?)", [
                (identity.session_id(source,"ses_bridge"), native_hash,
                 hashlib.sha256(f"extra-{slot}".encode()).hexdigest(), slot,
                 "0"*64, prepared.revision, 0)
                for slot in range(tail+1, MESSAGE_SLOT_WIDTH)])
        index._execute(source, fill)
        scan = index.begin_layout(source, "ses_bridge")
        missing_layout = index.finish_layout(source, scan, complete=True)
        index.missing_message_page(source, "ses_bridge", missing_layout)
        missing = MissingMessageLedger(index, runtime_id="rti_open").prepare(
            source, "ses_bridge", missing_layout, native_hash)
        missing_planned = [json.loads(batch.payload) for batch in plan_missing_batches(missing, **args)]
    hosted = {}
    async def capture(notifications):
        hosted[notifications[0]["method"]] = copy.deepcopy(notifications)
        return dict(accepted=len(notifications), rejected=[])
    host = RuntimeInstanceHost(ConnectorRuntimeHost("conn_a", AsyncMock(), AsyncMock(), strict_ingest_notifications=capture), RuntimeInstanceSpec("rti_open", "opencode", "Open"))
    for method in ("timeline.sync", "timeline.itemUpsert"):
        items = copy.deepcopy(result["ledger_initial"])
        items[-1]["turnId"] = "runtime-control"
        items[-1]["source"]["turn_id"] = "runtime-control"
        params = dict(runtime="opencode", runtimeId="rti_open", sessionId=identity.session_id(source,"ses_bridge"), externalSessionId="ses_bridge", turnId="runtime-control")
        params.update(dict(items=items, complete=False) if method=="timeline.sync" else dict(item=items[-1]))
        await host.publish_runtime_notifications_strict("opencode", [dict(method=method, params=params)])
    print(json.dumps(dict(session_id=identity.session_id(source, "ses_bridge"), generation=source.generation, items=result, planned=planned, missing_planned=missing_planned, mappings=mappings, hosted=hosted)))
asyncio.run(run())
"""


@pytest.fixture
def bridge():
    # Separate interpreters preserve the normal Server-only dependency boundary.
    # Opt-in requires an existing Connector dev interpreter, never auto-install.
    interpreter = os.environ.get("OPENCODE_CONNECTOR_TEST_PYTHON")
    if not interpreter:
        pytest.skip(
            "Set OPENCODE_CONNECTOR_TEST_PYTHON for the offline cross-project bridge"
        )
    for key in (
        "AGENT_CONNECTOR_DATA_DIR",
        "AGENT_CONNECTOR_KV_FILE",
        "AGENT_CONNECTOR_ATTACHMENTS_ROOT",
    ):
        if not os.environ.get(key):
            pytest.fail(
                "Connector bridge tests require explicit isolated storage paths"
            )

    process = subprocess.run(
        [interpreter, "-c", _CONNECTOR_SCRIPT],
        cwd=Path(__file__).resolve().parents[2] / "connector",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    if process.returncode:
        pytest.fail("Offline Connector bridge failed: " + process.stderr)
    value = json.loads(process.stdout)
    return SimpleNamespace(**value)


def test_hash_only_missing_items_roundtrip_real_server_model_without_native_id(bridge):
    original = bridge.items["ledger_restored"]
    missing = [TimelineItemIn.model_validate(i) for i in bridge.items["whole_missing"]]
    validate_batch(missing)
    assert [(i.id, i.orderSeq) for i in missing] == [
        (i["id"], i["orderSeq"]) for i in original
    ]
    for item in missing:
        value = item.model_dump(mode="json")
        assert (item.type, item.status, item.role) == ("system", "done", "system")
        assert item.source.itemId is None and item.source.itemType == "removedMessage"
        assert item.content["text"] == ""
        assert item.content["opencodeProjection"] == {
            "version": 1,
            "sourceGeneration": bridge.generation,
            "hidden": True,
            "partial": False,
        }
        assert "msg_bridge" not in json.dumps(value)
        assert item.revision > max(i["revision"] for i in original)
    returned = bridge.items["whole_returned"]
    assert [(i["id"], i["orderSeq"]) for i in returned] == [
        (i.id, i.orderSeq) for i in missing
    ]
    assert all(i["revision"] > missing[0].revision for i in returned)
    assert not returned[-1]["content"]["opencodeProjection"]["hidden"]


def test_missing_plan_full_block_passes_real_server_models_and_expanded_budgets(bridge):
    count, ids, orders = 0, set(), set()
    assert len(bridge.missing_planned) >= 2
    for batch in bridge.missing_planned:
        assert (
            len(json.dumps(batch, ensure_ascii=False, separators=(",", ":")).encode())
            <= 512 * 1024
        )
        for unit in batch["notifications"]:
            params = unit["params"]
            assert params["complete"] is False
            items = [TimelineItemIn.model_validate(i) for i in params["items"]]
            validate_batch(items)
            count += len(items)
            for item in items:
                assert item.id not in ids and item.orderSeq not in orders
                assert item.source.itemId is None
                assert item.content["opencodeProjection"]["hidden"] is True
                ids.add(item.id)
                orders.add(item.orderSeq)
    assert count == 1026 and orders == set(range(1026))


async def apply(handler, bridge, method, items):
    return await handler.apply(
        connector_id="conn_a",
        method=method,
        params={
            "sessionId": bridge.session_id,
            "runtime": "opencode",
            "runtimeId": RUNTIME_ID,
            "externalSessionId": "ses_bridge",
            **(
                {"items": items, "complete": False}
                if method == "timeline.sync"
                else {"item": items[0]}
            ),
        },
    )


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_failed_root_recovery_persists_hidden_intent_same_id_and_revision(
    store, bridge, method, tmp_path
):
    async def run():
        pair = bridge
        await upsert(store, pair.session_id, external="ses_bridge")
        handler = TimelineNotificationHandler(store)
        failed, restored = pair.items["failed"], pair.items["restored"]
        assert failed[0]["id"] == restored[0]["id"]
        await apply(handler, pair, method, failed)
        assert (await store.timeline.read(pair.session_id))[0].status == "failed"
        await apply(handler, pair, method, restored)
        row = (await store.timeline.read(pair.session_id))[0]
        assert row.status == "done" and row.revision == 2
        assert row.content["opencodeProjection"] == {
            "version": 1,
            "sourceGeneration": pair.generation,
            "hidden": True,
            "partial": False,
        }
        assert row.content["text"] == ""
        assert row.source.itemId == "msg_bridge" and row.source.itemType == "message"
        assert row.source.derivedKey == '["message",0]'
        assert "synthetic-secret" not in row.model_dump_json()
        assert "runtimeId" not in row.source.model_dump()
        # The dropped raw runtimeId is not an identity/ordering credential. The
        # immutable session binding still checks every later notification.
        sequence = await store.get_session_seq(pair.session_id)
        await apply(handler, pair, method, restored)
        assert await store.get_session_seq(pair.session_id) == sequence
        with pytest.raises(OpenCodeTimelineError, match="stale"):
            await apply(handler, pair, method, failed)
        await store.close()
        reopened = Store(tmp_path / "opencode-timeline.sqlite3")
        try:
            saved = (await reopened.timeline.read(pair.session_id))[0]
            assert saved.id == row.id and saved.content == row.content
            assert saved.revision == 2 and saved.contentHash == row.contentHash
        finally:
            await reopened.close()

    asyncio.run(run())


def test_streaming_and_partial_survive_real_canonical_model_and_ingest(store, bridge):
    async def run():
        pair = bridge
        await upsert(store, pair.session_id, external="ses_bridge")
        handler = TimelineNotificationHandler(store)
        streaming = pair.items["streaming"]
        assert streaming[1]["status"] == "running"
        await apply(handler, pair, "timeline.sync", streaming)
        rows = await store.timeline.read(pair.session_id)
        assert rows[1].status == "running" and rows[1].content["text"] == "Streaming"
        partial = pair.items["partial"]
        await apply(handler, pair, "timeline.sync", partial)
        rows = await store.timeline.read(pair.session_id)
        flags = rows[0].content["opencodeProjection"]
        assert (
            flags["partial"]
            and not flags["hidden"]
            and flags["gap"] == "unsupported_part_type"
        )
        assert rows[0].content["text"] and rows[0].revision == 2
        # A partial projection is NOT an absent-item deletion manifest.
        assert len(rows) == 2 and rows[1].content["text"] == "Streaming"

    asyncio.run(run())


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_adapter_runtime_id_remains_checked_before_pydantic_drops_extra_field(
    store, bridge, method
):
    async def run():
        pair = bridge
        await upsert(store, pair.session_id, external="ses_bridge")
        handler = TimelineNotificationHandler(store)
        items = pair.items["restored"]
        items[0]["source"]["runtimeId"] = "rti_wrong"
        with pytest.raises(OpenCodeTimelineError, match="scope"):
            await apply(handler, pair, method, items)
        assert not await store.timeline.read(pair.session_id)

    asyncio.run(run())


def test_actual_ledger_removed_part_tombstone_and_return_replace_same_server_row(
    store, bridge
):
    async def run():
        pair = bridge
        await upsert(store, pair.session_id, external="ses_bridge")
        handler = TimelineNotificationHandler(store)
        initial, removed, restored = (
            pair.items[key]
            for key in ("ledger_initial", "ledger_removed", "ledger_restored")
        )
        await apply(handler, pair, "timeline.sync", initial)
        assert len(await store.timeline.read(pair.session_id)) == 3
        await apply(handler, pair, "timeline.sync", removed)
        rows = await store.timeline.read(pair.session_id)
        assert rows[1].id == initial[1]["id"] and rows[1].orderSeq == 1
        assert rows[1].content["opencodeProjection"]["hidden"]
        assert rows[1].source.itemType == "removed" and rows[1].type == "system"
        await apply(handler, pair, "timeline.sync", restored)
        rows = await store.timeline.read(pair.session_id)
        assert rows[1].id == initial[1]["id"] and rows[1].orderSeq == 1
        assert (
            rows[1].type == "tool"
            and not rows[1].content["opencodeProjection"]["hidden"]
        )
        assert rows[1].revision > removed[1]["revision"]
        with pytest.raises(OpenCodeTimelineError, match="stale"):
            await apply(handler, pair, "timeline.sync", removed)
        assert len(await store.timeline.read(pair.session_id)) == 3

    asyncio.run(run())


def test_actual_planner_obeys_server_expanded_model_budget_and_ingests_all_parts(
    store, bridge
):
    async def run():
        pair = bridge
        await upsert(store, pair.session_id, external="ses_bridge")
        handler = TimelineNotificationHandler(store)
        assert len(pair.planned) >= 2
        expected = []
        for payload, mappings in zip(pair.planned, pair.mappings, strict=True):
            assert (
                len(
                    json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":")
                    ).encode()
                )
                <= 512 * 1024
            )
            notifications = payload["notifications"]
            assert 1 <= len(notifications) <= 100
            assert len(notifications) == len(mappings)
            for notification, mapping in zip(notifications, mappings, strict=True):
                params = notification["params"]
                assert (
                    notification["method"] == "timeline.sync"
                    and params["complete"] is False
                )
                raw = params["items"]
                assert [item["id"] for item in raw] == [item["id"] for item in mapping]
                assert all(
                    item["revision"] == ref["revision"]
                    for item, ref in zip(raw, mapping, strict=True)
                )
                models = [TimelineItemIn.model_validate(item) for item in raw]
                expanded = len(
                    json.dumps(
                        [item.model_dump(mode="python") for item in models],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode()
                )
                raw_bytes = len(
                    json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode()
                )
                assert expanded <= raw_bytes + len(raw) * 256 <= 500 * 1024
                validate_batch(models)
                await handler.apply(
                    connector_id="conn_a", method=notification["method"], params=params
                )
                expected.extend(raw)
        rows = await store.timeline.read(pair.session_id)
        assert len(rows) == len(expected) == 212
        assert [row.id for row in rows] == [item["id"] for item in expected]
        assert [row.orderSeq for row in rows] == list(range(212))
        assert all(row.revision == expected[0]["revision"] for row in rows)
        assert sum(row.content["opencodeProjection"]["hidden"] for row in rows) == 3

    asyncio.run(run())


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_real_host_through_server_dispatcher_preserves_nested_tool_input_and_hash(
    store, bridge, method
):
    async def run():
        await upsert(store, bridge.session_id, external="ses_bridge")
        realtime = SimpleNamespace(apply=AsyncMock(return_value=False))
        service = ConnectorNotificationService(store, realtime)
        values = bridge.hosted[method]
        for value in values:
            await service.apply(
                connector_id="conn_a", method=value["method"], params=value["params"]
            )
        rows = await store.timeline.read(bridge.session_id)
        expected = bridge.items["ledger_initial"][-1]
        row = next(item for item in rows if item.id == expected["id"])
        assert (
            row.content == expected["content"]
            and row.contentHash == expected["contentHash"]
        )
        assert row.content["input"] == {
            "turnId": "argument",
            "nested": [{"turn_id": "nested", "keep": 1}],
        }
        captured = realtime.apply.await_args.kwargs["params"]
        assert "turnId" not in captured
        item = captured["items"][-1] if method == "timeline.sync" else captured["item"]
        assert "turnId" not in item and "turn_id" not in item["source"]

    asyncio.run(run())


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_real_host_bytes_through_authenticated_http_preserve_tool_content(
    tmp_path, bridge, method, monkeypatch
):
    with make_client(tmp_path) as client:
        connector_id, token, _, _ = create_connector_and_session(client)
        value = client.app.state.store
        discovery = describe_inventory(
            {
                "runtimes": [
                    {
                        "runtimeId": "opencode",
                        "displayName": "OpenCode",
                        "status": "running",
                    }
                ]
            }
        )
        asyncio.run(
            value.replace_connector_runtime_types(connector_id, discovery.runtimeTypes)
        )
        # Create a real named instance with a deterministic fixture ID, not a
        # provider type using the reserved rti_ prefix.
        monkeypatch.setattr(
            runtime_repository, "generate_runtime_instance_id", lambda: RUNTIME_ID
        )
        asyncio.run(
            value.create_device_runtime(
                connector_id,
                runtime_type="opencode",
                name="OpenCode",
                config={},
                active=True,
            )
        )
        asyncio.run(
            upsert(
                value,
                bridge.session_id,
                connector=connector_id,
                runtime_id=RUNTIME_ID,
                external="ses_bridge",
            )
        )
        response = client.post(
            "/connector/ingest",
            headers={"Authorization": f"Bearer {token}"},
            json={"notifications": bridge.hosted[method]},
        )
        assert response.status_code == 200 and response.json()["accepted"] == 1, (
            response.text
        )
        rows = asyncio.run(value.timeline.read(bridge.session_id))
        expected = bridge.items["ledger_initial"][-1]
        row = next(item for item in rows if item.id == expected["id"])
        assert (
            row.content == expected["content"]
            and row.contentHash == expected["contentHash"]
        )
