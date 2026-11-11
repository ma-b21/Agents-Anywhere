"""Offline Publisher -> scoped Host -> authenticated HTTP -> real receipt journal."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from agent_server.infra.repositories import device_runtimes as runtime_repository
from runtime_fixtures import describe_inventory
from test_backend_mvp import create_connector_and_session, make_client
from test_opencode_session_identity import RUNTIME_ID, upsert

_SCRIPT = r"""
import asyncio, copy, json, sys, tempfile
import httpx
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.identity import SourceIdentityError, SourceIdentityStore, SourceTarget
from connector.runtimes.opencode.timeline import project_native_message
from connector.runtimes.opencode.timeline_index import TimelineIndex
from connector.runtimes.opencode.timeline_publish import TimelinePublisher
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.history_sync import HistoryReconciler
from connector.runtimes.opencode.window import LiveEventWindow
from connector.runtimes.opencode.live_preview import LivePreview
from connector.server.runtime_host import ConnectorRuntimeHost

class KV:
    def __init__(self): self.values = {}
    def get(self, key): return copy.deepcopy(self.values.get(key))
    def set(self, key, value): self.values[key] = copy.deepcopy(value)

async def run():
    kv = KV()
    identity = SourceIdentityStore(kv, owner="isolated-publisher/rti_open")
    target = SourceTarget("isolated-publisher", ("offline", 1, "http://127.0.0.1:43212", "2.2.5"))
    async def never(_): raise AssertionError("native requests are forbidden")
    try:
        await identity.calibrate(target, never)
    except SourceIdentityError as error:
        token = error.challenge_token
    source = await identity.calibrate(target, never, decision="new", confirmation=token)
    args = dict(identity=identity, source=source, native_session_id="ses_publish", runtime_id="rti_open")
    async def strict(notifications):
        print(json.dumps(dict(kind="request", notifications=notifications)), flush=True)
        return json.loads(await asyncio.to_thread(sys.stdin.readline))
    host = RuntimeInstanceHost(ConnectorRuntimeHost("isolated-publisher", AsyncMock(), AsyncMock(), strict_ingest_notifications=strict), RuntimeInstanceSpec("rti_open", "opencode", "Open"))
    window = LiveEventWindow()
    window.open()
    with tempfile.TemporaryDirectory(prefix="publish-http-") as directory:
        index = TimelineIndex(kv, identity, Path(directory)/"index.sqlite")
        index.initialize(source)
        scan = index.begin_layout(source, "ses_publish")
        index.append_layout_page(source, scan, ["msg_publish"])
        index.finish_layout(source, scan, complete=True)
        publisher = TimelinePublisher(index=index, host=host, source=source, window=window, runtime_id="rti_open", publication_lock=asyncio.Lock())
        print(json.dumps(dict(kind="ready", sessionId=identity.session_id(source,"ses_publish"), generation=source.generation)), flush=True)
        if sys.argv[1] == "preview":
            value = dict(id="msg_publish", type="assistant", time={"created":1}, content=[dict(type="text",text="")])
            projection = project_native_message(value, **args, first_order_seq=0, revision=1)
            ticket = window.begin_session("ses_publish")
            baseline = await publisher.publish_message("ses_publish", "msg_publish", projection, ticket=ticket)
            assert baseline.fully_accepted
            proof = window.seal_session(ticket)
            assert proof is not None
            preview = await publisher.publish_live_preview("ses_publish", "msg_publish", replace(projection,complete=False), {projection.items[1].id:LivePreview("fixture-preview",1,"临时流式内容")}, ticket=proof, guard=lambda:None)
            assert preview.fully_accepted and not preview.representation_complete
            value["content"][0].update(text="最终正文",time={"created":1,"completed":2})
            projection = project_native_message(value, **args, first_order_seq=0, revision=1)
            ticket = window.begin_session("ses_publish")
            final = await publisher.publish_message("ses_publish", "msg_publish", projection, ticket=ticket)
            print(json.dumps(dict(kind="done",results=[asdict(baseline),asdict(preview),asdict(final)],active=publisher._journal._active is not None)),flush=True)
            return
        tool = dict(type="tool", id="tool_publish", name="fixture", time={"created":1}, state={"status":"completed", "input":{"turnId":"argument","nested":[{"turn_id":"保真"}]}, "content":[{"type":"text","text":"output"}]})
        results = []
        for parts in ([tool], []):
            ticket = window.begin_session("ses_publish")
            value = dict(id="msg_publish", type="assistant", time={"created":1}, content=parts)
            projection = project_native_message(value, **args, first_order_seq=0, revision=1)
            result = await publisher.publish_message("ses_publish", "msg_publish", projection, ticket=ticket)
            results.append(dict(**asdict(result), fullyAccepted=result.fully_accepted, ticketCurrent=window.is_current(ticket)))
        native_reads = []
        if sys.argv[1] == "whole":
            current = []
            async def native(request):
                assert request.method == "GET" and request.url.path == "/api/session/ses_publish/message"
                native_reads.append(dict(request.url.params))
                return httpx.Response(200, json={"data":current,"cursor":{"next":None}})
            async with OpenCodeClient(OpenCodeEndpoint(target.connection_generation[2]), transport=httpx.MockTransport(native)) as client:
                history = HistoryReconciler(client=client,index=index,host=host,source=source,window=window,runtime_id="rti_open",history_lock=asyncio.Lock(),publication_lock=publisher._lock)
                for current in ([], [dict(id="msg_publish",type="assistant",time={"created":1},content=[tool])]):
                    ticket = window.begin_session("ses_publish")
                    result = await history.reconcile("ses_publish", ticket=ticket)
                    results.append(dict(**asdict(result),ticketCurrent=window.is_current(ticket)))
                assert history._publisher._journal._active is None and history._missing_publisher._journal._active is None
        def facts(conn, head):
            return [dict(row) for row in conn.execute("SELECT * FROM receipts")]
        rows = index._execute(source, facts)
        print(json.dumps(dict(kind="done", results=results, receipts=rows, active=publisher._journal._active is not None, dirty=list(window.dirty_sessions),nativeReads=native_reads)), flush=True)
asyncio.run(run())
"""


@pytest.mark.parametrize("bound,whole_missing", [(True, True), (False, True), (True, False), (False, False), (True, "preview")])
def test_real_publisher_http_receipts_update_only_accepted_journal_facts(
    tmp_path, monkeypatch, bound, whole_missing
):
    interpreter = os.environ.get("OPENCODE_CONNECTOR_TEST_PYTHON")
    if not interpreter:
        pytest.skip("Set OPENCODE_CONNECTOR_TEST_PYTHON for the offline bridge")
    for key in (
        "AGENT_CONNECTOR_DATA_DIR",
        "AGENT_CONNECTOR_KV_FILE",
        "AGENT_CONNECTOR_ATTACHMENTS_ROOT",
    ):
        if not os.environ.get(key):
            pytest.fail("Publisher bridge requires explicit isolated Connector storage")

    with make_client(tmp_path) as client:
        connector_id, token, _, _ = create_connector_and_session(client)
        store = client.app.state.store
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
            store.replace_connector_runtime_types(connector_id, discovery.runtimeTypes)
        )
        monkeypatch.setattr(
            runtime_repository, "generate_runtime_instance_id", lambda: RUNTIME_ID
        )
        asyncio.run(
            store.create_device_runtime(
                connector_id,
                runtime_type="opencode",
                name="OpenCode",
                config={},
                active=True,
            )
        )

        async def exchange():
            process = await asyncio.create_subprocess_exec(
                interpreter,
                "-c",
                _SCRIPT,
                "preview" if whole_missing == "preview" else "whole" if whole_missing else "part",
                cwd=Path(__file__).resolve().parents[2] / "connector",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            requests = []
            try:
                ready = json.loads(
                    await asyncio.wait_for(process.stdout.readline(), 30)
                )
                assert ready["kind"] == "ready"
                # An unknown native session may be imported by normal timeline
                # resolution. A pre-existing conflicting immutable native
                # binding, not simple absence, is the actual rejection case.
                await upsert(
                    store,
                    ready["sessionId"],
                    connector=connector_id,
                    runtime_id=RUNTIME_ID,
                    external="ses_publish" if bound else "ses_other",
                )
                while True:
                    packet = json.loads(
                        await asyncio.wait_for(process.stdout.readline(), 30)
                    )
                    if packet["kind"] == "done":
                        break
                    assert packet["kind"] == "request"
                    notifications = packet["notifications"]
                    requests.append(notifications)
                    # Original Host output enters HTTP unchanged. Only the actual
                    # Server response goes back to the child's strict Host.
                    response = client.post(
                        "/connector/ingest",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"notifications": notifications},
                    )
                    assert response.status_code == 200
                    assert response.json()["accepted"] == (1 if bound else 0)
                    if bound and len(requests) == 1:
                        original = notifications[0]["params"]["items"][1]
                        persisted = await store.timeline.read(ready["sessionId"])
                        tool = next(
                            item for item in persisted if item.id == original["id"]
                        )
                        assert tool.content == original["content"]
                        assert tool.contentHash == original["contentHash"]
                        assert tool.revision == original["revision"]
                    if whole_missing == "preview" and len(requests) == 2:
                        original = notifications[0]["params"]["items"][1]
                        persisted = await store.timeline.read(ready["sessionId"])
                        marked = next(item for item in persisted if item.id == original["id"])
                        assert marked.content == original["content"]
                        assert marked.contentHash == original["contentHash"]
                        assert marked.content["text"] == ""
                        assert marked.content["opencodeProjection"]["livePreview"]["text"] == "临时流式内容"
                    process.stdin.write(json.dumps(response.json()).encode() + b"\n")
                    await process.stdin.drain()
                assert await asyncio.wait_for(process.wait(), 10) == 0, (
                    await process.stderr.read()
                ).decode()
                rows = await store.timeline.read(ready["sessionId"])
                if whole_missing == "preview":
                    assert len(requests) == len(packet["results"]) == 3
                    assert packet["active"] is False
                    assert all(result["accepted_items"] == 2 for result in packet["results"])
                    assert [result["revision"] for result in packet["results"]] == sorted({result["revision"] for result in packet["results"]})
                    final = next(item for item in rows if item.source.itemType == "text")
                    assert final.content["text"] == "最终正文"
                    assert "livePreview" not in final.content["opencodeProjection"]
                    assert final.id == requests[1][0]["params"]["items"][1]["id"]
                    assert final.revision == packet["results"][-1]["revision"]
                    return
                assert len(requests) == (4 if whole_missing else 2)
                assert len(packet["receipts"]) == 2
                assert packet["active"] is False and packet["dirty"] == ["ses_publish"]
                first, second = packet["results"][:2]
                assert second["revision"] > first["revision"]
                for result in packet["results"][:2]:
                    assert result["fullyAccepted"] is bound and result["ticketCurrent"]
                    assert result["accepted_items"] == (2 if bound else 0)
                final_revision = requests[-1][0]["params"]["items"][0]["revision"]
                for row in packet["receipts"]:
                    assert (row["pending_revision"] is None) is bound
                    assert (row["accepted_revision"] == final_revision) is bound
                if bound:
                    assert len(rows) == 2
                    original = requests[0][0]["params"]["items"][1]
                    assert original["content"]["input"] == {
                        "turnId": "argument",
                        "nested": [{"turn_id": "保真"}],
                    }
                    assert all(row.revision == final_revision for row in rows)
                    assert all(
                        row.content["opencodeProjection"]["hidden"] for row in rows
                    ) is (not whole_missing)
                    assert [
                        item["id"] for item in requests[0][0]["params"]["items"]
                    ] == [item["id"] for item in requests[1][0]["params"]["items"]]
                else:
                    assert rows == []
                if whole_missing:
                    absent, restored = packet["results"][2:]
                    assert absent["read_complete"] is bound
                    assert (
                        absent["missing_candidates"]
                        == absent["attempted_missing_messages"]
                        == 1
                    )
                    assert absent["published_missing_messages"] == (1 if bound else 0)
                    assert absent["accepted_missing_items"] == (2 if bound else 0)
                    assert restored["read_complete"] is bound
                    assert restored["published_messages"] == (1 if bound else 0)
                    assert restored["missing_candidates"] == 0
                    assert len(packet["nativeReads"]) == 4
                    assert absent["ticketCurrent"] and restored["ticketCurrent"]
                    hidden = requests[2][0]["params"]["items"]
                    assert all(
                        i["source"]["itemType"] == "removedMessage" for i in hidden
                    )
                    assert all("itemId" not in i["source"] for i in hidden)
                    assert all(
                        i["content"]["opencodeProjection"]["hidden"] for i in hidden
                    )
                    assert [(i["id"], i["orderSeq"]) for i in hidden] == [
                        (i["id"], i["orderSeq"])
                        for i in requests[3][0]["params"]["items"]
                    ]
            finally:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 10)
                    except TimeoutError:
                        process.kill()
                        await asyncio.wait_for(process.wait(), 10)

        asyncio.run(exchange())
