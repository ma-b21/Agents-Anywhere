"""Offline native pending -> real scoped Host -> authenticated notice delivery."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from runtime_fixtures import describe_inventory
from test_backend_mvp import create_connector_and_session, make_client
from test_opencode_session_identity import RUNTIME_ID, upsert

from agent_server.infra.repositories import device_runtimes as runtime_repository

_SCRIPT = r"""
import asyncio, copy, json, sys, tempfile
from dataclasses import asdict
from pathlib import Path
from unittest.mock import AsyncMock
import httpx
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.identity import SourceIdentityError, SourceIdentityStore, SourceTarget
from connector.runtimes.opencode.notice_sync import NoticeReconciler
from connector.runtimes.opencode.session_calibration import SessionCalibrationOwner
from connector.runtimes.opencode.timeline_index import TimelineIndex
from connector.runtimes.opencode.window import LiveEventWindow
from connector.server.runtime_host import ConnectorRuntimeHost

class KV:
    def __init__(self): self.values = {}
    def get(self, key): return copy.deepcopy(self.values.get(key))
    def set(self, key, value): self.values[key] = copy.deepcopy(value)

async def run():
    kv = KV()
    identity = SourceIdentityStore(kv, owner="isolated-notice/rti_open")
    target = SourceTarget("isolated-notice", ("offline", 1, "http://127.0.0.1:43212", "2.2.5"))
    async def never(_): raise AssertionError("native probes forbidden")
    try: await identity.calibrate(target, never)
    except SourceIdentityError as error: token = error.challenge_token
    source = await identity.calibrate(target, never, decision="new", confirmation=token)
    reads, empty = [], False
    whole = sys.argv[1] == "whole"
    async def native(request):
        assert request.method == "GET"
        reads.append(request.url.path)
        if request.url.path == "/api/session/ses_notice":
            return httpx.Response(200, json={"data":dict(id="ses_notice",time={"created":1,"updated":2},location={"directory":"/isolated"})})
        if request.url.path == "/api/session/active":
            return httpx.Response(200, json={"data":{}})
        if request.url.path.endswith("/message"):
            return httpx.Response(200, json={"data":[dict(id="msg_bridge",type="assistant",time={"created":1},content=[dict(type="text",text="offline history")])],"cursor":{"next":None}})
        if request.url.path.endswith("/inbox"):
            return httpx.Response(200, json={"data":[]})
        if empty: return httpx.Response(200, json={"data":[]})
        if request.url.path.endswith("/permission"):
            value = dict(id="per_bridge", sessionID="ses_notice", action="edit", resources=["PRIVATE_RESOURCE"])
        else:
            value = dict(id="frm_bridge", sessionID="ses_notice", title="PRIVATE_TITLE", fields=[dict(key="secret", type="string", hidden=True, default="PRIVATE_DEFAULT")])
        return httpx.Response(200, json={"data":[value]})
    async def deliver(items):
        print(json.dumps(dict(kind="request", items=items)), flush=True)
        response = json.loads(await asyncio.to_thread(sys.stdin.readline))
        return response["results"]
    async def strict(notifications):
        print(json.dumps(dict(kind="request", notifications=notifications)), flush=True)
        return json.loads(await asyncio.to_thread(sys.stdin.readline))
    base = ConnectorRuntimeHost("isolated-notice", AsyncMock(), AsyncMock(), notice_delivery=deliver, strict_ingest_notifications=strict)
    base._runtime_kv = kv
    host = RuntimeInstanceHost(base, RuntimeInstanceSpec("rti_open", "opencode", "Open"))
    window = LiveEventWindow(); window.open()
    with tempfile.TemporaryDirectory(prefix="whole-http-") as directory:
      async with OpenCodeClient(OpenCodeEndpoint(target.connection_generation[2]), transport=httpx.MockTransport(native)) as client:
        args = dict(client=client, host=host, identity=identity, source=source, window=window, native_session_id="ses_notice", runtime_id="rti_open", session_lock=asyncio.Lock(), publication_lock=asyncio.Lock())
        if whole:
            index = TimelineIndex(kv, identity, Path(directory)/"index.sqlite"); index.initialize(source)
            sync = SessionCalibrationOwner(**args, index=index, history_lock=asyncio.Lock())
        else:
            sync = NoticeReconciler(**args)
        print(json.dumps(dict(kind="ready", sessionId=identity.session_id(source,"ses_notice"))), flush=True)
        results, snapshots, error = [], [], None
        try:
            for phase in range(2):
                empty = bool(phase)
                result = await sync.reconcile() if whole else await sync.reconcile(ticket=window.begin_session("ses_notice"))
                results.append(asdict(result))
                if whole and not result.ready: break
                snapshots.append(sync.snapshot())
        except Exception as exc:
            error = dict(type=type(exc).__name__, message=str(exc))
        print(json.dumps(dict(kind="done", results=results, snapshots=snapshots, error=error, reads=reads, dirty=list(window.dirty_sessions),proofs=window.clean_proof_count,runtimeDirty=window.runtime_dirty)), flush=True)
asyncio.run(run())
"""


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("whole", [True, False])
def test_real_notice_coordinator_authenticated_http_receipts(
    tmp_path, monkeypatch, bound, whole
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
            pytest.fail("Notice bridge requires explicit isolated Connector storage")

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
                "whole" if whole else "notice",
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
                await upsert(
                    store,
                    ready["sessionId"],
                    connector=connector_id,
                    runtime="opencode" if bound else "codex",
                    runtime_id=RUNTIME_ID if bound else "codex",
                    external="ses_notice",
                )
                while True:
                    packet = json.loads(
                        await asyncio.wait_for(process.stdout.readline(), 30)
                    )
                    if packet["kind"] == "done":
                        break
                    assert packet["kind"] == "request"
                    if "notifications" in packet:
                        notifications = packet["notifications"]
                        response = client.post(
                            "/connector/ingest",
                            headers={"Authorization": f"Bearer {token}"},
                            json={"notifications": notifications},
                        )
                        assert response.status_code == (200 if bound else 400), (
                            response.text
                        )
                        if bound:
                            assert response.json()["accepted"] == len(notifications)
                        else:
                            assert (
                                response.json()["detail"]["code"]
                                == "session_identity_conflict"
                            )
                        process.stdin.write(
                            json.dumps(response.json()).encode() + b"\n"
                        )
                        await process.stdin.drain()
                        continue
                    items = packet["items"]
                    requests.append(items)
                    assert "PRIVATE" not in json.dumps(items)
                    response = client.post(
                        "/connector/notice-delivery",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"deliveryVersion": 1, "items": items},
                    )
                    assert response.status_code == 200, response.text
                    outcomes = {r["outcome"] for r in response.json()["results"]}
                    assert outcomes == (
                        {"published"}
                        if bound and items[0]["operation"] == "upsert"
                        else {"admitted"}
                        if bound
                        else {"rejected"}
                    )
                    process.stdin.write(json.dumps(response.json()).encode() + b"\n")
                    await process.stdin.drain()
                assert await asyncio.wait_for(process.wait(), 10) == 0, (
                    await process.stderr.read()
                ).decode()
                assert packet["dirty"] == ([] if whole and bound else ["ses_notice"])
                assert packet["proofs"] == (1 if whole and bound else 0)
                assert packet["runtimeDirty"]
                assert "PRIVATE" not in json.dumps(packet)
                if bound:
                    assert packet["error"] is None
                    assert len(requests) == 6
                    assert len(packet["reads"]) == (18 if whole else 4)
                    if whole:
                        assert all(
                            r["ready"] and r["reason"] is None
                            for r in packet["results"]
                        )
                    else:
                        assert all(
                            r["snapshot_ready"]
                            and r["delivery_requests"] == 3
                            and r["checkpointed_notices"] == 2
                            for r in packet["results"]
                        )
                    first, second = packet["snapshots"]
                    assert len(first["notices"]) == 2 and second["notices"] == []
                    assert all(
                        n["type"] == "notification"
                        and not n["actions"]
                        and n["revision"] == 1
                        for n in first["notices"]
                    )
                    assert {w["noticeId"] for w in second["watermarks"]} == {
                        n["noticeId"] for n in first["notices"]
                    }
                    assert all(
                        w["settled"] and w["revision"] == 2
                        for w in second["watermarks"]
                    )
                    assert first["leaseId"] != second["leaseId"]
                    if whole:
                        rows = await store.timeline.read(ready["sessionId"])
                        assert any(
                            row.content.get("text") == "offline history" for row in rows
                        )
                elif whole:
                    assert packet["error"]["type"] == "OpenCodeProjectionUnavailable"
                    assert requests == []
                    assert len(packet["reads"]) == 5 and packet["snapshots"] == []
                    assert packet["results"] == []
                else:
                    assert len(requests) == 1 and packet["reads"] == []
                    assert packet["results"] == [] and packet["snapshots"] == []
                    assert packet["error"]["type"] == "NoticeOutboxResyncRequired"
            finally:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 10)
                    except TimeoutError:
                        process.kill()
                        await asyncio.wait_for(process.wait(), 10)

        asyncio.run(exchange())
