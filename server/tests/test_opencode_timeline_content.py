from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from runtime_fixtures import seed_runtime_inventory
from test_backend_mvp import create_connector_and_session, make_client
from test_opencode_session_identity import NEW_ID, RUNTIME_ID, upsert
from test_opencode_timeline_ingest import entry
from test_opencode_timeline_ingest import store as store  # noqa: PLC0414 -- fixture re-export

from agent_server.services.connector_notifications import (
    ConnectorNotificationService,
)
from agent_server.services.ingest_effects import IngestEffect

CONTENT = {
    "kind": "runtime",
    "input": {
        "turnId": "argument",
        "nested": [{"turn_id": "nested", "keep": 1}],
        "content": {"turnId": "data"},
    },
}


@pytest.mark.parametrize("runtime", ["opencode", "codex", "claude", None])
@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_dispatcher_exempts_only_explicit_opencode_timeline_item_content(
    runtime, method
):
    async def run():
        item = {
            "content": copy.deepcopy(CONTENT),
            "source": {"turn_id": "control"},
            "turnId": "control",
            "metadata": {"content": {"turnId": "not opaque"}},
        }
        key = "items" if method == "timeline.sync" else "item"
        params = {
            "runtime": runtime,
            "turnId": "control",
            "metadata": {"content": {"turn_id": "not opaque"}},
            key: [item] if key == "items" else item,
        }
        original = copy.deepcopy(params)
        realtime = SimpleNamespace(apply=AsyncMock(return_value=False))
        handler = SimpleNamespace(apply=AsyncMock(return_value=IngestEffect()))
        service = ConnectorNotificationService(None, realtime)
        service._handlers = (handler,)
        await service.apply(connector_id="conn_a", method=method, params=params)
        captured = handler.apply.await_args.kwargs["params"]
        actual = captured[key][0] if key == "items" else captured[key]
        expected = (
            CONTENT
            if runtime == "opencode"
            else {"kind": "runtime", "input": {"nested": [{"keep": 1}], "content": {}}}
        )
        assert actual["content"] == expected
        assert actual["source"] == {} and "turnId" not in actual
        assert actual["metadata"] == {"content": {}}
        assert captured["metadata"] == {"content": {}} and "turnId" not in captured
        assert params == original
        actual["content"]["new"] = True
        assert params == original

    asyncio.run(run())


@pytest.mark.parametrize("method", ["session.state.updated", "session.turnEnded"])
def test_non_timeline_cleanup_and_dedicated_turn_end_semantics_are_unchanged(method):
    async def run():
        params = {
            "runtime": "opencode",
            "turnId": "control",
            "content": copy.deepcopy(CONTENT),
        }
        handler = SimpleNamespace(apply=AsyncMock(return_value=IngestEffect()))
        service = ConnectorNotificationService(
            None, SimpleNamespace(apply=AsyncMock(return_value=False))
        )
        service._handlers = (handler,)
        await service.apply(connector_id="conn_a", method=method, params=params)
        captured = handler.apply.await_args.kwargs["params"]
        if method == "session.turnEnded":
            assert captured == params
        else:
            assert "turnId" not in captured
            assert captured["content"] == {
                "kind": "runtime",
                "input": {"nested": [{"keep": 1}], "content": {}},
            }

    asyncio.run(run())


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_content_exception_does_not_authorize_spoofed_legacy_session(store, method):
    async def run():
        await upsert(store, NEW_ID, runtime="codex")
        raw = entry(content=copy.deepcopy(CONTENT)).model_dump()
        params = {
            "runtime": "opencode",
            "runtimeId": RUNTIME_ID,
            "sessionId": NEW_ID,
            **({"items": [raw]} if method == "timeline.sync" else {"item": raw}),
        }
        service = ConnectorNotificationService(
            store, SimpleNamespace(apply=AsyncMock(return_value=False))
        )
        with pytest.raises(ValueError):
            await service.apply(connector_id="conn_a", method=method, params=params)
        assert not await store.timeline.read(NEW_ID)

    asyncio.run(run())


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_real_http_preserves_opaque_content_and_matching_hash(tmp_path, method):
    with make_client(tmp_path) as client:
        connector_id, token, _, _ = create_connector_and_session(client)
        value = client.app.state.store
        asyncio.run(
            seed_runtime_inventory(
                value,
                connector_id,
                {
                    "runtimes": [
                        {
                            "runtimeId": "opencode",
                            "displayName": "OpenCode",
                            "status": "running",
                        }
                    ]
                },
            )
        )
        asyncio.run(value.set_device_runtime_config(connector_id, "opencode", {}))
        asyncio.run(
            upsert(value, NEW_ID, connector=connector_id, runtime_id="opencode")
        )
        raw = entry(content=copy.deepcopy(CONTENT)).model_dump()
        hashed = {key: raw[key] for key in ("type", "status", "role", "content")}
        raw["contentHash"] = (
            "sha256:"
            + hashlib.sha256(
                json.dumps(
                    hashed, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
        )
        raw["turnId"] = "control"
        raw["source"]["turn_id"] = "control"
        params = {
            "sessionId": NEW_ID,
            "runtime": "opencode",
            "runtimeId": "opencode",
            "turnId": "control",
            **(
                {"items": [raw], "complete": False}
                if method == "timeline.sync"
                else {"item": raw}
            ),
        }
        response = client.post(
            "/connector/ingest",
            headers={"Authorization": f"Bearer {token}"},
            json={"notifications": [{"method": method, "params": params}]},
        )
        assert response.status_code == 200 and response.json()["accepted"] == 1, (
            response.text
        )
        rows = asyncio.run(value.timeline.read(NEW_ID))
        assert len(rows) == 1 and rows[0].content == CONTENT
        assert rows[0].contentHash == raw["contentHash"]
