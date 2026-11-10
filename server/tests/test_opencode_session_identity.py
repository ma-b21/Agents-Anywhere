from __future__ import annotations

import asyncio
import hashlib

import pytest
from runtime_fixtures import seed_runtime_inventory
from sqlalchemy import update
from test_backend_mvp import create_connector_and_session, make_client
from test_runtime_instance_routing import _insert_connector

from agent_server.infra.db import sessions
from agent_server.infra.db.migrations import upgrade_database
from agent_server.infra.repositories.facade import Store
from agent_server.services.connector_notifications import (
    SessionInventoryNotificationHandler,
    SessionNotificationHandler,
    SessionSourceNotificationHandler,
    SessionStateNotificationHandler,
    TimelineNotificationHandler,
)

NATIVE_ID = "ses_reused_by_new_source"
RUNTIME_ID = "rti_open"


def aa_id(generation):
    return "opencode-" + hashlib.sha256(generation.encode()).hexdigest()


OLD_ID, NEW_ID = aa_id("old-generation"), aa_id("new-generation")


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "opencode-identity.sqlite3"
    upgrade_database(db_url=f"sqlite+aiosqlite:///{path}")
    value = Store(path)
    asyncio.run(_insert_connector(value, "conn_a"))
    asyncio.run(_insert_connector(value, "conn_b"))
    try:
        yield value
    finally:
        asyncio.run(value.close())


async def upsert(
    store,
    session_id,
    *,
    connector="conn_a",
    runtime="opencode",
    runtime_id=RUNTIME_ID,
    external=NATIVE_ID,
    title=None,
):
    return await store.upsert_connector_session(
        connector_id=connector,
        session_id=session_id,
        runtime=runtime,
        runtime_id=runtime_id,
        external_session_id=external,
        cwd="/repo",
        title=title,
    )


@pytest.mark.parametrize("old_kind", ["imported", "takeover", "platform"])
def test_new_generation_native_id_reuse_does_not_update_or_resolve_old_session(
    store, old_kind
):
    async def run():
        await upsert(store, OLD_ID, title="old source")
        if old_kind == "takeover":
            await store.set_takeover(OLD_ID, True)
        elif old_kind == "platform":
            async with store.engine.begin() as conn:
                await conn.execute(
                    update(sessions)
                    .where(sessions.c.id == OLD_ID)
                    .values(origin="platform")
                )
        args = {
            "connector_id": "conn_a",
            "session_id": NEW_ID,
            "external_session_id": NATIVE_ID,
            "runtime": "opencode",
            "runtime_id": RUNTIME_ID,
        }
        with pytest.raises(KeyError):
            await store.resolve_connector_session_id(**args)
        missing = await store.resolve_connector_session_binding(**args)
        assert missing.sessionId is None and missing.boundConnectorId is None
        created = await upsert(store, NEW_ID, title="new source")
        assert created.id == NEW_ID
        assert (await store.get_session(OLD_ID)).title == "old source"
        assert await store.resolve_connector_session_id(**args) == NEW_ID
        assert (
            await store.resolve_connector_session_binding(**args)
        ).sessionId == NEW_ID
        again = await upsert(store, NEW_ID, title="new source updated")
        assert again.id == NEW_ID and again.title == "new source updated"
        assert (await store.get_session(OLD_ID)).title == "old source"

    asyncio.run(run())


@pytest.mark.parametrize("with_runtime", [False, True])
def test_explicit_opencode_identity_wins_even_when_external_points_at_other_generation(
    store, with_runtime
):
    async def run():
        await upsert(store, OLD_ID)
        await upsert(store, NEW_ID)
        await store.set_takeover(OLD_ID, True)
        args = {
            "connector_id": "conn_a",
            "session_id": NEW_ID,
            "external_session_id": NATIVE_ID,
        }
        if with_runtime:
            args.update(runtime="opencode", runtime_id=RUNTIME_ID)
        assert await store.resolve_connector_session_id(**args) == NEW_ID
        binding = await store.resolve_connector_session_binding(**args)
        assert binding.sessionId == NEW_ID and binding.runtime == "opencode"

    asyncio.run(run())


def test_untyped_missing_id_cannot_infer_opencode_source_from_native_alias(store):
    async def run():
        await upsert(store, OLD_ID)
        with pytest.raises(KeyError):
            await store.resolve_connector_session_id(
                connector_id="conn_a", session_id=NEW_ID, external_session_id=NATIVE_ID
            )
        binding = await store.resolve_connector_session_binding(
            connector_id="conn_a",
            session_id=NEW_ID,
            external_session_id=NATIVE_ID,
            source_runtime="opencode",
            source_runtime_id=RUNTIME_ID,
        )
        assert binding.sessionId is None and binding.runtime == "opencode"

    asyncio.run(run())


@pytest.mark.parametrize("runtime", ["codex", "claude", "dsh"])
@pytest.mark.parametrize("kind", ["imported", "takeover", "platform"])
def test_legacy_external_alias_and_explicit_platform_takeover_precedence_are_preserved(
    store, runtime, kind
):
    async def run():
        runtime_id = "rti_legacy"
        old = await upsert(store, "legacy_old", runtime=runtime, runtime_id=runtime_id)
        if kind == "takeover":
            await store.set_takeover(old.id, True)
        elif kind == "platform":
            async with store.engine.begin() as conn:
                await conn.execute(
                    update(sessions)
                    .where(sessions.c.id == old.id)
                    .values(origin="platform")
                )
        repeated = await upsert(
            store,
            "legacy_new",
            runtime=runtime,
            runtime_id=runtime_id,
            title="alias update",
        )
        assert repeated.id == old.id
        args = {
            "connector_id": "conn_a",
            "session_id": "legacy_missing",
            "external_session_id": NATIVE_ID,
            "runtime": runtime,
            "runtime_id": runtime_id,
        }
        assert await store.resolve_connector_session_id(**args) == old.id
        assert (
            await store.resolve_connector_session_binding(**args)
        ).sessionId == old.id
        # An explicit platform/taken-over row must still win over a different alias.
        await upsert(
            store,
            "legacy_other",
            runtime=runtime,
            runtime_id=runtime_id,
            external="other-native",
        )
        if kind != "imported":
            args["session_id"] = old.id
            args["external_session_id"] = "other-native"
            assert await store.resolve_connector_session_id(**args) == old.id
            assert (
                await store.resolve_connector_session_binding(**args)
            ).sessionId == old.id

    asyncio.run(run())


@pytest.mark.parametrize("mismatch", ["connector", "instance", "runtime"])
def test_explicit_binding_mismatch_is_not_hidden_by_matching_external_alias(
    store, mismatch
):
    async def run():
        await upsert(store, OLD_ID)
        args = {
            "connector_id": "conn_a",
            "session_id": OLD_ID,
            "external_session_id": NATIVE_ID,
            "runtime": "opencode",
            "runtime_id": RUNTIME_ID,
        }
        if mismatch == "connector":
            args["connector_id"] = "conn_b"
        elif mismatch == "instance":
            args["runtime_id"] = "rti_other"
        else:
            args["runtime"] = "codex"
            args["runtime_id"] = "rti_codex"
        binding = await store.resolve_connector_session_binding(**args)
        assert binding.sessionId is None
        assert binding.boundConnectorId == "conn_a"
        assert (
            binding.boundRuntime == "opencode" and binding.boundRuntimeId == RUNTIME_ID
        )
        with pytest.raises(KeyError):
            await store.resolve_connector_session_id(**args)
        with pytest.raises(ValueError, match="immutable"):
            await store.upsert_connector_session(**args, cwd="/repo")
        original = await store.get_session(OLD_ID)
        assert original.connectorId == "conn_a" and original.runtime == "opencode"

    asyncio.run(run())


def item(session_id, item_id, runtime_id=RUNTIME_ID):
    return {
        "id": item_id,
        "sessionId": session_id,
        "type": "message",
        "status": "done",
        "role": "assistant",
        "content": {"text": item_id, "format": "markdown"},
        "source": {
            "runtime": "opencode",
            "runtimeId": runtime_id,
            "sessionId": NATIVE_ID,
            "itemId": item_id,
        },
        "orderSeq": 1,
        "revision": 1,
        "contentHash": "sha256:" + hashlib.sha256(item_id.encode()).hexdigest(),
        "createdAt": "2026-11-10T00:00:00Z",
        "updatedAt": "2026-11-10T00:00:00Z",
    }


async def timeline(store, session_id):
    rows, _has_more = await store.list_timeline_latest(session_id=session_id, limit=100)
    return rows


def test_real_notification_handlers_keep_meta_source_state_and_timeline_in_new_generation(
    store,
):
    async def run():
        await upsert(store, OLD_ID, title="old source")
        await store.set_takeover(OLD_ID, True)
        scope = {
            "sessionId": NEW_ID,
            "externalSessionId": NATIVE_ID,
            "runtime": "opencode",
            "runtimeId": RUNTIME_ID,
        }
        effect = await SessionNotificationHandler(store).apply(
            connector_id="conn_a",
            method="session.meta.upsert",
            params={**scope, "cwd": "/repo", "title": "new source"},
        )
        assert effect.session_id == NEW_ID
        effect = await SessionSourceNotificationHandler(store).apply(
            connector_id="conn_a",
            method="session.source.updated",
            params={
                **scope,
                "availability": "archived",
                "observationOrigin": "inventory",
            },
        )
        assert effect.session_id == NEW_ID
        state = await SessionStateNotificationHandler(store).apply(
            connector_id="conn_a",
            method="session.state.updated",
            params={**scope, "status": "running"},
        )
        assert state.session_id == NEW_ID and state.runtime_state["sessionId"] == NEW_ID
        assert await store.get_active_run(OLD_ID) is None
        assert await store.get_active_run(NEW_ID) is not None
        effect = await TimelineNotificationHandler(store).apply(
            connector_id="conn_a",
            method="timeline.itemUpsert",
            params={**scope, "item": item(NEW_ID, "new-item")},
        )
        assert effect.session_id == NEW_ID
        assert not await timeline(store, OLD_ID)
        assert [row.id for row in await timeline(store, NEW_ID)] == ["new-item"]
        old, new = await store.get_session(OLD_ID), await store.get_session(NEW_ID)
        assert old.title == "old source" and old.sourceAvailability == "available"
        assert new.title == "new source" and new.sourceAvailability == "archived"

    asyncio.run(run())


def test_unknown_opencode_timeline_id_never_falls_back_into_old_native_alias(store):
    async def run():
        await upsert(store, OLD_ID)
        effect = await TimelineNotificationHandler(store).apply(
            connector_id="conn_a",
            method="timeline.itemUpsert",
            params={
                "sessionId": NEW_ID,
                "runtime": "opencode",
                "runtimeId": RUNTIME_ID,
                "item": item(NEW_ID, "not-for-old"),
            },
        )
        assert effect.session_id is None
        assert not await timeline(store, OLD_ID)

    asyncio.run(run())


async def inventory(store, session_id, *, complete, runtime="opencode"):
    handler = SessionInventoryNotificationHandler(store)
    scope = {
        "runtime": runtime,
        "runtimeId": RUNTIME_ID,
        "scanToken": "source-generation-scan",
    }
    await handler.apply(
        connector_id="conn_a", method="session.inventory.begin", params=scope
    )
    return await handler.apply(
        connector_id="conn_a",
        method="session.inventory.complete",
        params={
            **scope,
            "complete": complete,
            "sessions": [
                {
                    "sessionId": session_id,
                    "externalSessionId": NATIVE_ID,
                    "sourceState": "archived",
                }
            ],
        },
    )


@pytest.mark.parametrize("complete", [False, True])
def test_inventory_unknown_generation_does_not_observe_old_native_alias(
    store, complete
):
    async def run():
        await upsert(store, OLD_ID)
        await inventory(store, NEW_ID, complete=complete)
        old = await store.get_session(OLD_ID)
        assert old.sourceAvailability == ("missing" if complete else "available")
        with pytest.raises(KeyError):
            await store.get_session(NEW_ID)

    asyncio.run(run())


@pytest.mark.parametrize("complete", [False, True])
def test_inventory_explicit_generation_keeps_observed_and_missing_rows_separate(
    store, complete
):
    async def run():
        await upsert(store, OLD_ID)
        await upsert(store, NEW_ID)
        await inventory(store, NEW_ID, complete=complete)
        old, new = await store.get_session(OLD_ID), await store.get_session(NEW_ID)
        assert old.sourceAvailability == ("missing" if complete else "available")
        assert new.sourceAvailability == "archived"

    asyncio.run(run())


@pytest.mark.parametrize("runtime", ["codex", "claude", "dsh"])
@pytest.mark.parametrize("complete", [False, True])
def test_inventory_legacy_runtime_can_still_observe_external_alias(
    store, runtime, complete
):
    async def run():
        await upsert(store, "legacy_old", runtime=runtime)
        await inventory(store, "legacy_unknown", complete=complete, runtime=runtime)
        assert (await store.get_session("legacy_old")).sourceAvailability == "archived"

    asyncio.run(run())


def test_actual_http_ingest_does_not_fold_meta_state_or_buffered_timeline_into_previous_generation(
    tmp_path,
):
    with make_client(tmp_path) as client:
        connector_id, token, _, _ = create_connector_and_session(client)
        store = client.app.state.store
        asyncio.run(
            seed_runtime_inventory(
                store,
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
        asyncio.run(store.set_device_runtime_config(connector_id, "opencode", {}))
        asyncio.run(
            upsert(
                store,
                OLD_ID,
                connector=connector_id,
                runtime_id="opencode",
                title="old source",
            )
        )
        asyncio.run(store.set_takeover(OLD_ID, True))
        scope = {
            "sessionId": NEW_ID,
            "externalSessionId": NATIVE_ID,
            "runtime": "opencode",
            "runtimeId": "opencode",
        }
        result = client.post(
            "/connector/ingest",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "notifications": [
                    {
                        "method": "session.meta.upsert",
                        "params": {**scope, "cwd": "/repo", "title": "new source"},
                    },
                    {
                        "method": "session.source.updated",
                        "params": {
                            **scope,
                            "availability": "available",
                            "observationOrigin": "inventory",
                        },
                    },
                    {
                        "method": "session.state.updated",
                        "params": {**scope, "status": "running"},
                    },
                    {
                        "method": "timeline.itemUpsert",
                        "params": {
                            **scope,
                            "item": item(NEW_ID, "http-new-item", "opencode"),
                        },
                    },
                ]
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["accepted"] == 4 and result.json()["rejected"] == [], (
            result.text
        )
        assert asyncio.run(store.get_session(OLD_ID)).title == "old source"
        assert asyncio.run(store.get_session(NEW_ID)).title == "new source"
        assert asyncio.run(store.get_active_run(OLD_ID)) is None
        assert asyncio.run(store.get_active_run(NEW_ID)) is not None
        assert not asyncio.run(timeline(store, OLD_ID))
        # The strict receipt can ACK the bounded buffer, not yet the database.
        # Flush via the existing owned writer before checking persistence.
        asyncio.run(client.app.state.timeline_write_buffer.flush_session(NEW_ID))
        assert [row.id for row in asyncio.run(timeline(store, NEW_ID))] == [
            "http-new-item"
        ]
