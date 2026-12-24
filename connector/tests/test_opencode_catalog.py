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
from connector.runtimes.opencode.errors import OpenCodeHTTPError, OpenCodeProtocolError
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
        if path == "/api/config":
            return []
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
        for query in ("model/x", "a:b/model/x", "model/x hot"):
            assert (await catalog.list("model", a, query=query)).models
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


def test_model_catalog_prioritizes_project_and_matches_native_names(tmp_path):
    async def run():
        native = CatalogNative()
        catalog = ProjectCatalogs(native)
        scope = RuntimeCatalogContext(cwd=str(tmp_path))
        model = "atlas-v4.1-flash-1214"
        project = {"providerID": "lab", "model": model}
        config = {
            "model": project,
            "providers": {
                "lab": {
                    "settings": {"apiKey": "do-not-forward"},
                    "models": {
                        model: {},
                        "extra": {},
                        "inactive": {},
                        "missing": {},
                    },
                }
            },
        }
        rows = [
            {"providerID": "standard", "id": f"other-{i}", "enabled": True}
            for i in range(205)
        ]
        rows += [
            {
                "providerID": provider,
                "id": model,
                "name": "Atlas V4.1 Flash 1214",
                "enabled": True,
                "variants": [{"id": "high"}],
            }
            for provider in ("standard", "lab")
        ]
        rows += [
            {"providerID": "lab", "id": "extra", "enabled": True},
            {"providerID": "lab", "id": "inactive", "enabled": False},
        ]

        async def read(path, *, params):
            assert params == {"location[directory]": scope.cwd}
            native.calls.append(path)
            if path == "/api/config":
                return [
                    {"type": "directory", "path": str(tmp_path)},
                    {
                        "type": "document",
                        "path": str(tmp_path / "opencode.json"),
                        "info": config,
                    },
                ]
            assert path == "/api/model"
            return {"location": {"directory": scope.cwd}, "data": rows}

        native.client.read_json = read
        first = await catalog.list("model", scope, limit=200)
        expected = [model_selection_id("lab", model, v) for v in (None, "high")]
        assert [x.id for x in first.models[:3]] == [
            *expected,
            model_selection_id("lab", "extra", None),
        ]
        assert first.models[0].metadata["projectDefault"] is True
        assert len(first.models) == 200
        for query in ("lab/" + model, "ATLAS 1214 lab", "lab Atlas1214"):
            matches = await catalog.list("model", scope, query=query)
            assert [x.id for x in matches.models] == expected
        variant = await catalog.list("model", scope, query="lab/atlas high")
        assert [x.id for x in variant.models] == expected[1:]
        assert not (await catalog.list("model", scope, query="ab/atlas")).models
        assert not (
            await catalog.list(
                "model", scope, query=expected[0].replace('"lab"', '"LAB"')
            )
        ).models
        assert (
            await catalog.list("model", scope, query=expected[0])
        ).models == first.models[:1]
        for query in ("atlas1214", "1214"):
            matches = await catalog.list("model", scope, query=query)
            assert len(matches.models) == 4
            assert [x.id for x in matches.models[:2]] == expected
        for query in ("missing", "inactive", "do-not-forward", "---"):
            assert not (await catalog.list("model", scope, query=query)).models
        assert "do-not-forward" not in repr(catalog.entries)
        assert "do-not-forward" not in str(model_catalog_payload(first))
        assert native.calls.count("/api/config") == 1
        config["model"] = {"providerID": "standard", "model": model}
        changed = await catalog.list("model", scope, refresh=True)
        assert changed.models[0].id == model_selection_id("standard", model, None)
        assert changed.revision != first.revision

    asyncio.run(run())


def test_optional_project_config_never_replaces_authoritative_model_list(tmp_path):
    async def run():
        native = CatalogNative()
        catalog = ProjectCatalogs(native)
        original = native.read_json
        scope = RuntimeCatalogContext(cwd=str(tmp_path))
        for value in (
            OpenCodeHTTPError(404),
            TimeoutError(),
            {"unverified": "data"},
            [{"type": "document", "info": {"model": ["invalid"]}}],
            [
                {
                    "type": "document",
                    "path": str(tmp_path.parent / "different" / "opencode.json"),
                    "info": {"model": {"providerID": "a:b", "model": "model/x"}},
                }
            ],
        ):

            async def read(path, *, params, value=value):
                if path == "/api/config":
                    if isinstance(value, Exception):
                        raise value
                    return value
                return await original(path, params=params)

            native.client.read_json = read
            observed = await catalog.list("model", scope, refresh=True)
            assert len(observed.models) == 2
            assert not any(m.metadata.get("projectDefault") for m in observed.models)

    asyncio.run(run())


@pytest.mark.parametrize("builtin_first", [False, True])
def test_cold_catalog_waits_for_configured_provider_without_caching_partial(
    tmp_path, builtin_first
):
    async def run():
        native = CatalogNative()
        catalog = ProjectCatalogs(native)
        scope = RuntimeCatalogContext(cwd=str(tmp_path))
        count = 0
        ready = True
        builtin = {"providerID": "other", "id": "public", "enabled": True}
        custom = {"providerID": "local", "id": "custom", "enabled": True}

        async def read(path, *, params):
            nonlocal count
            if path == "/api/config":
                return [
                    {
                        "type": "document",
                        "info": {"providers": {"local": {"models": {"custom": {}}}}},
                    }
                ]
            count += 1
            rows = [builtin] if builtin_first else []
            if ready and count > 1:
                rows = [custom]
            return {"location": {"directory": scope.cwd}, "data": rows}

        native.read_json = read
        one, two = await asyncio.gather(
            catalog.list("model", scope), catalog.list("model", scope)
        )
        assert one == two and count == 2
        assert one.models[0].id == model_selection_id("local", "custom", None)
        assert not one.models[0].metadata.get("projectDefault")
        ready = False
        partial = await asyncio.gather(
            *(catalog.list("model", scope, refresh=True) for _ in range(4))
        )
        assert count == 5 and not catalog.entries and not catalog.locks
        assert all(len(page.models) == int(builtin_first) for page in partial)
        ready = True
        assert await catalog.list("model", scope) == one
        assert count == 6

    asyncio.run(run())


def test_inline_catalog_cannot_mask_a_project_provider_still_starting(tmp_path):
    async def run():
        native = CatalogNative()
        catalog = ProjectCatalogs(native)
        scope = RuntimeCatalogContext(cwd=str(tmp_path))
        config_calls = model_calls = 0

        async def read(path, *, params):
            nonlocal model_calls, config_calls
            if path == "/api/config":
                config_calls += 1
                if config_calls > 1:
                    raise TimeoutError()
                return [
                    {
                        "type": "document",
                        "info": {"providers": {"base": {"models": {"public": {}}}}},
                    },
                    {
                        "type": "document",
                        "path": str(tmp_path / "opencode.jsonc"),
                        "info": {"providers": {"lab": {"models": {"custom": {}}}}},
                    },
                ]
            model_calls += 1
            rows = [{"providerID": "base", "id": "public", "enabled": True}]
            if model_calls == 3:
                rows.append({"providerID": "lab", "id": "custom", "enabled": True})
            return {"location": {"directory": scope.cwd}, "data": rows}

        native.read_json = read
        result = await catalog.list("model", scope, limit=1)
        assert config_calls == 1 and model_calls == 3
        assert result.models[0].id == model_selection_id("lab", "custom", None)
        assert await catalog.list("model", scope, limit=1) == result
        assert config_calls == 1 and model_calls == 3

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
