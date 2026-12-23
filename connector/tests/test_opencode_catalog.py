from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_opencode_control import create, rig

from connector.runtime_protocol import (
    RuntimeCatalogContext,
    RuntimeConflictError,
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode.catalog import ProjectCatalogs
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.sessions import model_selection_id
from connector.server.runtime_rpc_payloads import (
    agent_catalog_payload,
    model_catalog_payload,
)


class CatalogNative:
    def __init__(self):
        self.client = self
        self.runtime_id = "rti_local"
        self.calls = []
        self.version = 0
        self.detail = AsyncMock()
        self.wait = None

    def resolve(self, aa, external, *, owned):
        assert aa == "aa" and not owned
        return external

    def check(self):
        pass

    async def read_json(self, path, *, params):
        scope = params["location[directory]"]
        self.calls.append((path, scope))
        if self.wait:
            await self.wait.wait()
        name = f"{scope[-1]}-{self.version}"
        rows = [
            {
                "id": "model/x",
                "modelID": "different",
                "providerID": "a:b",
                "name": name,
                "enabled": True,
                "settings": {"apiKey": "private-secret"},
                "variants": [
                    {"id": "hot", "settings": {"secret": "private-secret"}},
                    {"id": "ignored", "disabled": True},
                ],
            },
            {"enabled": False},
        ]
        if path == "/api/agent":
            rows = [
                {
                    "id": ident,
                    "name": ident,
                    "description": "private-secret",
                    "request": {"token": "private-secret"},
                    "mode": mode,
                    "hidden": hidden,
                }
                for ident, mode, hidden in (
                    ("explore", "subagent", False),
                    ("build", "primary", False),
                    ("plan", "all", False),
                    ("title", "primary", True),
                )
            ]
        return {"location": {"directory": scope}, "data": rows}


def test_context_cache_ttl_and_public_projection(tmp_path):
    async def run():
        native = CatalogNative()
        now = [0]
        catalog = ProjectCatalogs(native, clock=lambda: now[0])
        a, b = [RuntimeCatalogContext(cwd=str(tmp_path / x)) for x in ("A", "B")]
        first, second, again = await asyncio.gather(
            catalog.list("model", a), catalog.list("model", b), catalog.list("model", a)
        )
        assert (
            first == again
            and first.revision != second.revision
            and len(native.calls) == 2
        )
        assert first.context == a and second.context == b
        assert [m.selection_id for m in first.models] == [
            model_selection_id("a:b", "model/x", v) for v in (None, "hot")
        ]
        assert "private-secret" not in str(model_catalog_payload(first))
        assert "private-secret" not in repr(catalog.entries)
        filtered = await catalog.list("model", a, query="HOT", limit=1)
        assert (
            filtered.models == first.models[1:] and filtered.revision == first.revision
        )
        native.version = 1
        assert (await catalog.list("model", a)).revision == first.revision
        assert (await catalog.list("model", a, refresh=True)).revision != first.revision
        now[0] = 31
        assert (await catalog.list("model", b)).revision != second.revision
        agents = await catalog.list("agent", a)
        assert [i.selection_id for i in agents.agents] == ["build", "plan"]
        assert "private-secret" not in str(agent_catalog_payload(agents))
        assert not catalog.locks
        for i in range(20):
            await catalog.list(
                "agent", RuntimeCatalogContext(cwd=str(tmp_path / str(i)))
            )
        assert len(catalog.entries) == 16

    asyncio.run(run())


def test_native_session_scope_and_outdated_response(tmp_path):
    async def run():
        native = CatalogNative()
        catalog = ProjectCatalogs(native)
        native.detail.return_value = SimpleNamespace(cwd=str(tmp_path))
        context = RuntimeCatalogContext(session_id="aa", external_session_id="ses_1")
        data = await catalog.list("agent", context)
        assert data.context == context and native.calls == [
            ("/api/agent", str(tmp_path))
        ]
        with pytest.raises(RuntimeInvalidRequestError):
            await catalog.list(
                "model",
                RuntimeCatalogContext(
                    session_id="aa",
                    external_session_id="ses_1",
                    cwd=str(tmp_path / "B"),
                ),
            )
        native.wait = asyncio.Event()
        pending = asyncio.create_task(catalog.list("model", context))
        await asyncio.sleep(0)
        catalog.clear()
        native.wait.set()
        assert (await pending).models
        assert len(native.calls) == 3
        catalog.clear()
        read = native.read_json

        async def changing(*args, **kwargs):
            catalog.clear()
            return await read(*args, **kwargs)

        native.read_json = changing
        with pytest.raises(RuntimeUnavailableError):
            await catalog.list("model", context)
        assert not catalog.entries and not catalog.locks
        native.read_json = AsyncMock(
            return_value={
                "location": {"directory": str(tmp_path / "another")},
                "data": [],
            }
        )
        with pytest.raises(OpenCodeProtocolError):
            await catalog.list("agent", context)

    asyncio.run(run())


def test_standalone_selection_changes_report_native_state_and_do_not_start_a_turn(
    tmp_path,
):
    async def run():
        c, n, _ = await rig(tmp_path)
        async with c.client:
            res = await create(c, tmp_path)
            native = res.result["externalSessionId"]
            n.inboxes.clear()
            choices = {
                "agent": "plan",
                "model": model_selection_id("local", "test", "fast"),
            }
            result = await c.update_selections("aa", native, choices)
            assert result.result["state"]["selections"] == choices
            assert [item[0].split("/")[-1] for item in n.writes] == [
                "session",
                "prompt",
                "agent",
                "model",
            ]
            assert (await c.update_selections("aa", native, choices)).ok
            assert len(n.writes) == 4
            n.selection_mode = "ignored"
            with pytest.raises(RuntimeConflictError, match="unconfirmed"):
                await c.update_selections("aa", native, {"agent": "build"})
            n.running = True
            with pytest.raises(RuntimeConflictError, match="idle"):
                await c.update_selections("aa", native, {"agent": "build"})
            assert len(n.writes) == 5

    asyncio.run(run())
