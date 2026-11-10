"""Offline native directory -> real scoped Connector Host -> authenticated HTTP."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path

import pytest
from runtime_fixtures import describe_inventory
from test_backend_mvp import create_connector_and_session, make_client
from test_opencode_session_identity import OLD_ID, RUNTIME_ID, upsert

from agent_server.infra.repositories import device_runtimes as runtime_repository

_SCRIPT = r"""
import asyncio, copy, json, sys
from dataclasses import asdict
from unittest.mock import AsyncMock
import httpx
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.identity import SOURCE_IDENTITY_KEY, SourceIdentityError, SourceIdentityStore, SourceTarget
from connector.runtimes.opencode.inventory_sync import InventoryReconciler
from connector.runtimes.opencode.window import LiveEventWindow
from connector.server.runtime_host import ConnectorRuntimeHost

class KV:
    def __init__(self): self.values = {}
    def get(self, key): return copy.deepcopy(self.values.get(key))
    def set(self, key, value): self.values[key] = copy.deepcopy(value)

async def run():
    mode = sys.argv[1]
    kv = KV()
    identity = SourceIdentityStore(kv, owner="isolated-inventory/rti_open")
    target = SourceTarget("offline", ("offline", 1, "http://127.0.0.1:43212", "2.2.5"))
    async def never(_): raise AssertionError("native probes forbidden")
    try: await identity.calibrate(target, never)
    except SourceIdentityError as error: confirmation = error.challenge_token
    source = await identity.calibrate(target, never, decision="new", confirmation=confirmation)
    reads = []
    window = LiveEventWindow(); window.open()
    window.begin_session("ses_dirty")
    async def native(request):
        assert request.method == "GET" and request.url.path == "/api/session"
        assert not await request.aread()
        reads.append(dict(request.url.params))
        assert dict(request.url.params) in (
            {"limit":"100", "order":"desc"},
            {"limit":"100", "cursor":"tail"},
        )
        if mode == "empty": return httpx.Response(200, json={"data":[],"cursor":{}})
        if "cursor" not in request.url.params:
            row = dict(id="ses_keep", time={"created":1,"updated":2}, location={"directory":"/offline"},title="offline keep")
            return httpx.Response(200, json={"data":[row],"cursor":{"next":"tail"}})
        if mode == "bad_tail": return httpx.Response(200, json={"data":[{"id":"ses_bad"}],"cursor":{}})
        row = dict(id="ses_archived", time={"created":3,"updated":4,"archived":0}, location={"directory":"/offline"},parentID="ses_keep")
        return httpx.Response(200, json={"data":[row],"cursor":{}})
    async def strict(notifications):
        print(json.dumps(dict(kind="request",notifications=notifications)), flush=True)
        response = json.loads(await asyncio.to_thread(sys.stdin.readline))
        if mode == "event_after_complete" and notifications[0]["method"] == "session.inventory.complete":
            window.append({"type":"session.updated","data":{}},session_id="ses_keep")
        return response
    base = ConnectorRuntimeHost("isolated-inventory",AsyncMock(),AsyncMock(),strict_ingest_notifications=strict)
    base._runtime_kv = kv
    host = RuntimeInstanceHost(base,RuntimeInstanceSpec("rti_open","opencode","OpenCode"))
    ids = {native:identity.session_id(source,native) for native in ("ses_keep","ses_archived")}
    print(json.dumps(dict(kind="ready",ids=ids)),flush=True)
    result = error = None
    async with OpenCodeClient(OpenCodeEndpoint(target.connection_generation[2]),transport=httpx.MockTransport(native)) as client:
        sync = InventoryReconciler(client=client,host=host,identity=identity,source=source,window=window,runtime_id="rti_open",inventory_lock=asyncio.Lock(),publication_lock=asyncio.Lock())
        try: result = asdict(await sync.reconcile())
        except Exception as exc: error = dict(type=type(exc).__name__,message=str(exc))
    print(json.dumps(dict(kind="done",result=result,error=error,reads=reads,dirty=list(window.dirty_sessions),runtimeDirty=window.runtime_dirty,inventoryAcked=kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"],anchors=kv.values[SOURCE_IDENTITY_KEY]["anchors"])),flush=True)
asyncio.run(run())
"""


@pytest.mark.parametrize(
    "mode",
    [
        "complete",
        "empty",
        "bad_tail",
        "partial",
        "complete_rejected",
        "unauthorized",
        "event_after_complete",
    ],
)
def test_inventory_real_host_authenticated_receipts_and_missing_safety(
    tmp_path, monkeypatch, mode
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
            pytest.fail("Inventory bridge requires isolated Connector storage")
    with make_client(tmp_path) as client:
        connector_id, token, codex_session_id, _ = create_connector_and_session(client)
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
        if mode in {"partial", "complete_rejected"}:

            async def unavailable_storage(*_args, **_kwargs):
                raise OSError("synthetic inventory storage unavailable")

            monkeypatch.setattr(
                store,
                "refresh_unchanged_session_source"
                if mode == "partial"
                else "complete_session_inventory",
                unavailable_storage,
            )

        async def exchange():
            process = await asyncio.create_subprocess_exec(
                interpreter,
                "-c",
                _SCRIPT,
                mode,
                cwd=Path(__file__).resolve().parents[2] / "connector",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            sent = []
            try:
                ready = json.loads(
                    await asyncio.wait_for(process.stdout.readline(), 30)
                )
                assert ready["kind"] == "ready"
                # Same native alias in an earlier source generation must not
                # protect the old AA row from missing or overwrite that row.
                await upsert(
                    store,
                    OLD_ID,
                    connector=connector_id,
                    external="ses_keep",
                    title="prior generation",
                )
                await upsert(
                    store,
                    "other-runtime",
                    connector=connector_id,
                    runtime="codex",
                    runtime_id="codex",
                    external="other-native",
                )
                old_codex = await store.get_session(codex_session_id)
                while True:
                    packet = json.loads(
                        await asyncio.wait_for(process.stdout.readline(), 30)
                    )
                    if packet["kind"] == "done":
                        break
                    assert packet["kind"] == "request"
                    notifications = copy.deepcopy(packet["notifications"])
                    sent.append(copy.deepcopy(notifications))
                    response = client.post(
                        "/connector/ingest",
                        headers={
                            "Authorization": f"Bearer {'invalid' if mode == 'unauthorized' else token}"
                        },
                        json={"notifications": notifications},
                    )
                    assert response.status_code == (
                        401 if mode == "unauthorized" else 200
                    ), response.text
                    process.stdin.write(json.dumps(response.json()).encode() + b"\n")
                    await process.stdin.drain()
                assert await asyncio.wait_for(process.wait(), 10) == 0, (
                    await process.stderr.read()
                ).decode()
                successful = mode in {"complete", "empty"}
                remote_complete = mode in {"complete", "empty", "event_after_complete"}
                assert packet["inventoryAcked"] is successful
                assert (packet["result"] is not None) is successful
                assert (packet["error"] is None) is successful
                assert packet["runtimeDirty"] and "ses_dirty" in packet["dirty"]
                old = await store.get_session(OLD_ID)
                assert old.title == "prior generation"
                assert old.sourceAvailability == (
                    "missing" if remote_complete else "available"
                )
                assert (
                    await store.get_session("other-runtime")
                ).sourceAvailability == "available"
                assert (
                    await store.get_session(codex_session_id)
                ).sourceAvailability == old_codex.sourceAvailability
                completes = [
                    n
                    for request in sent
                    for n in request
                    if n["method"] == "session.inventory.complete"
                ]
                assert len(completes) == int(
                    mode
                    in {
                        "complete",
                        "empty",
                        "complete_rejected",
                        "event_after_complete",
                    }
                )
                assert all(n["params"]["complete"] is True for n in completes)
                if mode in {"complete", "event_after_complete"}:
                    keep = await store.get_session(ready["ids"]["ses_keep"])
                    archived = await store.get_session(ready["ids"]["ses_archived"])
                    assert (
                        keep.title == "offline keep"
                        and keep.sourceAvailability == "available"
                    )
                    assert archived.sourceAvailability == "archived"
                    assert len(packet["reads"]) == 2
                if mode in {"bad_tail", "partial", "complete_rejected"}:
                    assert (
                        await store.get_session(ready["ids"]["ses_keep"])
                    ).title == "offline keep"
                    assert packet["anchors"][0]["id"] == "ses_keep"
                if mode == "unauthorized":
                    assert packet["reads"] == [] and packet["anchors"] == []
                if mode == "event_after_complete":
                    assert packet["error"]["type"] == "OpenCodeCalibrationChanged"
                if mode == "empty":
                    assert packet["result"]["observed_sessions"] == 0
                    assert len(sent) == 2 and len(packet["reads"]) == 1
            finally:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 10)
                    except TimeoutError:
                        process.kill()
                        await asyncio.wait_for(process.wait(), 10)

        asyncio.run(exchange())
