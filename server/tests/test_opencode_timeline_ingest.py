from __future__ import annotations

import asyncio
import json

import pytest
from runtime_fixtures import seed_runtime_inventory
from test_backend_mvp import create_connector_and_session, make_client
from test_opencode_session_identity import (
    NATIVE_ID,
    NEW_ID,
    RUNTIME_ID,
    upsert,
)
from test_runtime_instance_routing import _insert_connector

from agent_server.core.models import TimelineItemIn
from agent_server.core.opencode_timeline import (
    OPENCODE_MAX_ORDER_SEQ,
    OpenCodeTimelineError,
)
from agent_server.core.protocol import PROTOCOL_MAX_REVISION
from agent_server.infra.db.migrations import upgrade_database
from agent_server.infra.redis_coordinator import RedisCoordinator
from agent_server.infra.repositories.facade import Store
from agent_server.infra.timeline_broker import TimelineBroker
from agent_server.services.connector_notifications import TimelineNotificationHandler
from agent_server.services.timeline_write_buffer import TimelineWriteBuffer


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "opencode-timeline.sqlite3"
    upgrade_database(db_url=f"sqlite+aiosqlite:///{path}")
    value = Store(path)
    asyncio.run(_insert_connector(value, "conn_a"))
    asyncio.run(_insert_connector(value, "conn_b"))
    try:
        yield value
    finally:
        asyncio.run(value.close())


def entry(name="part-a", order=10, revision=1, **changes):
    payload = {
        "id": name,
        "sessionId": NEW_ID,
        "type": "message",
        "status": "done",
        "role": "assistant",
        "content": {"kind": "markdown", "text": "synthetic"},
        "source": {"runtime": "opencode", "sessionId": NATIVE_ID, "itemId": name},
        "orderSeq": order,
        "revision": revision,
        "contentHash": "sha256:fixed-to-test-more-than-hash",
    }
    payload.update(changes)
    return TimelineItemIn.model_validate(payload)


async def persist(value, items, **changes):
    args = {
        "connector_id": "conn_a",
        "runtime_id": RUNTIME_ID,
        "session_id": NEW_ID,
        "items": items,
    }
    args.update(changes)
    return await value.sync_opencode_timeline_items(**args)


def test_new_earlier_message_part_keeps_runtime_order_instead_of_appending(store):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry("old-root", 0), entry("later-message", 2052)])
        await persist(store, [entry("late-old-part", 1)])
        assert [
            (row.id, row.orderSeq) for row in await store.timeline.read(NEW_ID)
        ] == [("old-root", 0), ("late-old-part", 1), ("later-message", 2052)]

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        {"type": "system"},
        {"status": "failed"},
        {"role": "system"},
        {"content": {"text": "changed under same hash"}},
        {"orderSeq": 5},
        {"contentHash": "sha256:changed"},
        {"createdAt": "2026-11-01T00:00:00Z"},
        {"updatedAt": "2026-11-01T00:00:00Z"},
        {"completedAt": "2026-11-01T00:00:00Z"},
        {"source": {"runtime": "opencode", "sessionId": NATIVE_ID, "event": "updated"}},
    ],
)
def test_higher_revision_updates_every_canonical_runtime_field_even_with_same_hash(
    store, changes
):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry()])
        before = await store.get_session_seq(NEW_ID)
        updated = entry(revision=2, **changes)
        result = await persist(store, [updated])
        assert result.changed and result.items[0].revision == 2
        assert await store.get_session_seq(NEW_ID) == before + 1
        for key, value in changes.items():
            actual = getattr((await store.timeline.read(NEW_ID))[0], key)
            assert (
                actual.model_dump(exclude_none=True) if key == "source" else actual
            ) == value

    asyncio.run(run())


@pytest.mark.parametrize("revision", [1, 2])
def test_equal_retry_is_idempotent_and_higher_same_state_only_advances_durable_highwater(
    store, revision
):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry()])
        before = (await store.timeline.read(NEW_ID))[0]
        sequence = await store.get_session_seq(NEW_ID)
        result = await persist(store, [entry(revision=revision)])
        assert not result.changed and not result.items
        after = (await store.timeline.read(NEW_ID))[0]
        assert after.revision == revision and after.updatedSeq == before.updatedSeq
        assert (
            after.createdAt == before.createdAt and after.updatedAt == before.updatedAt
        )
        assert await store.get_session_seq(NEW_ID) == sequence

    asyncio.run(run())


@pytest.mark.parametrize("revision, reason", [(2, "stale"), (3, "conflicts")])
def test_stale_or_equal_conflicting_revision_rejects_whole_batch_without_side_effects(
    store, revision, reason
):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry(revision=3)])
        before = await store.timeline.read(NEW_ID)
        sequence = await store.get_session_seq(NEW_ID)
        observed = (await store.get_session(NEW_ID)).sourceObservedAt
        with pytest.raises(OpenCodeTimelineError, match=reason):
            await persist(
                store,
                [
                    entry("new-valid", 30),
                    entry(revision=revision, content={"text": "conflict"}),
                ],
                source_observed_at="2026-11-09T00:00:00Z",
            )
        assert await store.timeline.read(NEW_ID) == before
        assert await store.get_session_seq(NEW_ID) == sequence
        assert (await store.get_session(NEW_ID)).sourceObservedAt == observed

    asyncio.run(run())


def test_restart_preserves_highwater_even_when_identical_content_did_not_bump_sequence(
    store,
):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry()])
        await persist(store, [entry(revision=50)])
        reopened = Store(db_url=str(store.engine.url))
        try:
            with pytest.raises(OpenCodeTimelineError, match="stale"):
                await persist(reopened, [entry(revision=49)])
            assert not (await persist(reopened, [entry(revision=50)])).changed
            assert (
                await persist(reopened, [entry(revision=51, content={"text": "new"})])
            ).changed
        finally:
            await reopened.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["same-id", "same-slot", "existing-slot"])
def test_duplicate_ids_or_ordering_slots_are_rejected_atomically(store, kind):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry()])
        rows = {
            "same-id": [entry("b", 20), entry("b", 21)],
            "same-slot": [entry("b", 20), entry("c", 20)],
            "existing-slot": [entry("b", 20), entry("c", 10)],
        }[kind]
        before = await store.timeline.read(NEW_ID)
        with pytest.raises(OpenCodeTimelineError, match="unique"):
            await persist(store, rows)
        assert await store.timeline.read(NEW_ID) == before

    asyncio.run(run())


@pytest.mark.parametrize(
    "field, value",
    [
        ("orderSeq", -1),
        ("orderSeq", OPENCODE_MAX_ORDER_SEQ + 1),
        ("revision", 0),
        ("revision", PROTOCOL_MAX_REVISION + 1),
    ],
)
def test_numeric_range_errors_reject_whole_batch_before_writing(store, field, value):
    async def run():
        await upsert(store, NEW_ID)
        bad = entry("bad", 20).model_copy(update={field: value})
        with pytest.raises(OpenCodeTimelineError, match="revision"):
            await persist(store, [entry("valid", 10), bad])
        assert not await store.timeline.read(NEW_ID)

    asyncio.run(run())


def test_integer_column_and_revision_upper_bound_are_accepted_without_coercion(store):
    async def run():
        await upsert(store, NEW_ID)
        result = await persist(
            store, [entry("boundaries", OPENCODE_MAX_ORDER_SEQ, PROTOCOL_MAX_REVISION)]
        )
        assert result.items[0].orderSeq == OPENCODE_MAX_ORDER_SEQ
        assert result.items[0].revision == PROTOCOL_MAX_REVISION

    asyncio.run(run())


@pytest.mark.parametrize(
    "first, second", [(True, 1), (1, True), (False, 0), (0, False)]
)
@pytest.mark.parametrize("revision", [1, 2])
def test_same_hash_json_bool_and_number_are_not_identical_projections(
    store, first, second, revision
):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry(content={"nested": [{"value": first}]})])
        changed = entry(revision=revision, content={"nested": [{"value": second}]})
        if revision == 1:
            with pytest.raises(OpenCodeTimelineError, match="conflicts"):
                await persist(store, [changed])
        else:
            result = await persist(store, [changed])
            assert result.changed
            assert type(result.items[0].content["nested"][0]["value"]) is type(second)

    asyncio.run(run())


def test_projection_reads_reuse_owned_transaction_instead_of_checkout_third_connection(
    store, monkeypatch
):
    async def run():
        await upsert(store, NEW_ID)

        async def no_separate_read(*_args, **_kwargs):
            raise AssertionError("strict projection must use its owned DB connection")

        monkeypatch.setattr(store.timeline, "read_many", no_separate_read)
        await persist(store, [entry()])
        assert (
            await persist(store, [entry(revision=2, content={"text": "new"})])
        ).changed

    asyncio.run(run())


@pytest.mark.parametrize(
    "field", ["connector", "runtime-id", "native", "source-runtime", "session"]
)
def test_repository_rechecks_authoritative_binding_and_each_native_scope(store, field):
    async def run():
        await upsert(store, NEW_ID)
        args, changes = {}, {}
        if field == "connector":
            args["connector_id"] = "conn_b"
        elif field == "runtime-id":
            args["runtime_id"] = "rti_other"
        elif field == "native":
            changes["source"] = {"runtime": "opencode", "sessionId": "ses_wrong"}
        elif field == "source-runtime":
            changes["source"] = {"runtime": "codex", "sessionId": NATIVE_ID}
        else:
            changes["sessionId"] = "wrong-session"
        with pytest.raises(OpenCodeTimelineError):
            await persist(store, [entry(**changes)], **args)
        assert not await store.timeline.read(NEW_ID)

    asyncio.run(run())


@pytest.mark.parametrize("runtime", ["codex", "claude", "dsh"])
def test_forged_opencode_source_cannot_enable_policy_for_legacy_bound_session(
    store, runtime
):
    async def run():
        await upsert(store, NEW_ID, runtime=runtime)
        with pytest.raises(OpenCodeTimelineError, match="binding"):
            await persist(store, [entry()])
        assert not await store.timeline.read(NEW_ID)

    asyncio.run(run())


@pytest.mark.parametrize("items", [[], [entry()]])
def test_opencode_repository_complete_snapshot_is_rejected_even_when_empty(
    store, items
):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry(revision=3)])
        with pytest.raises(OpenCodeTimelineError, match="protected rebase"):
            await store.replace_timeline_snapshot(session_id=NEW_ID, items=items)
        assert (await store.timeline.read(NEW_ID))[0].revision == 3

    asyncio.run(run())


@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
@pytest.mark.parametrize("buffered", [False, True])
def test_real_handlers_use_durable_policy_and_never_admit_opencode_to_legacy_buffer(
    store, method, buffered
):
    async def run():
        await upsert(store, NEW_ID)
        buffer = None
        if buffered:
            coordinator = RedisCoordinator()
            buffer = TimelineWriteBuffer(
                store, TimelineBroker(coordinator), coordinator
            )

            async def must_not_accept(**_kwargs):
                raise AssertionError("OpenCode must bypass legacy pending/cache")

            buffer.accept = must_not_accept
        handler = TimelineNotificationHandler(store, timeline_write_buffer=buffer)

        async def apply(value):
            return await handler.apply(
                connector_id="conn_a",
                method=method,
                params={
                    "sessionId": NEW_ID,
                    "runtime": "opencode",
                    "runtimeId": RUNTIME_ID,
                    **(
                        {"items": [value.model_dump()]}
                        if method == "timeline.sync"
                        else {"item": value.model_dump()}
                    ),
                },
            )

        try:
            await apply(entry("later", 2000))
            result = await apply(entry("earlier", 5, 3))
            assert result.session_id == NEW_ID and not result.timeline_pending
            assert [row.id for row in await store.timeline.read(NEW_ID)] == [
                "earlier",
                "later",
            ]
            with pytest.raises(OpenCodeTimelineError, match="stale"):
                await apply(entry("earlier", 5, 2))
            await apply(entry("earlier", 5, 4))
            assert (await store.timeline.read(NEW_ID))[0].revision == 4
        finally:
            if buffer is not None:
                await buffer.close()

    asyncio.run(run())


def test_preexisting_pending_is_flushed_before_strict_decision_and_cache_is_invalidated(
    store,
):
    async def run():
        await upsert(store, NEW_ID)
        coordinator = RedisCoordinator()
        buffer = TimelineWriteBuffer(store, TimelineBroker(coordinator), coordinator)
        handler = TimelineNotificationHandler(store, timeline_write_buffer=buffer)

        async def apply(value):
            return await asyncio.wait_for(
                handler.apply(
                    connector_id="conn_a",
                    method="timeline.itemUpsert",
                    params={
                        "sessionId": NEW_ID,
                        "runtime": "opencode",
                        "runtimeId": RUNTIME_ID,
                        "item": value.model_dump(),
                    },
                ),
                timeout=20,
            )

        try:
            await buffer.accept(session_id=NEW_ID, item=entry(revision=3))
            assert not await store.timeline.read(NEW_ID)
            with pytest.raises(OpenCodeTimelineError, match="stale"):
                await apply(entry(revision=2))
            assert (await store.timeline.read(NEW_ID))[0].revision == 3
            await apply(entry(revision=4, content={"text": "strict-new"}))
            assert (await store.timeline.read(NEW_ID))[0].content == {
                "text": "strict-new"
            }
            lane = await buffer._lane(NEW_ID)
            assert not lane.latest and lane.max_order_seq is None and not lane.seeded
            await buffer.flush_session(NEW_ID)
            assert (await store.timeline.read(NEW_ID))[0].revision == 4
        finally:
            await buffer.close()

    asyncio.run(asyncio.wait_for(run(), timeout=40))


@pytest.mark.parametrize("runtime", ["codex", "claude", "dsh"])
@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
@pytest.mark.parametrize("buffered", [False, True])
def test_legacy_handlers_keep_append_order_and_arrival_revision_semantics(
    store, runtime, method, buffered
):
    async def run():
        await upsert(store, NEW_ID, runtime=runtime)
        buffer = None
        if buffered:
            coordinator = RedisCoordinator()
            buffer = TimelineWriteBuffer(
                store, TimelineBroker(coordinator), coordinator
            )
        handler = TimelineNotificationHandler(store, timeline_write_buffer=buffer)

        async def apply(name, order, revision, text):
            value = entry(
                name,
                order,
                revision,
                source={"runtime": runtime, "sessionId": NATIVE_ID},
                content={"text": text},
                contentHash="sha256:" + text,
            ).model_dump()
            return await asyncio.wait_for(
                handler.apply(
                    connector_id="conn_a",
                    method=method,
                    params={
                        "sessionId": NEW_ID,
                        "runtime": runtime,
                        "runtimeId": RUNTIME_ID,
                        **(
                            {"items": [value]}
                            if method == "timeline.sync"
                            else {"item": value}
                        ),
                    },
                ),
                timeout=20,
            )

        try:
            await apply("first", 100, 5, "first")
            await apply("late", 1, 1, "late")
            await apply("first", 100, 2, "lower-arrival")
            if buffer is not None:
                await buffer.flush_session(NEW_ID)
            rows = await store.timeline.read(NEW_ID)
            assert [row.id for row in rows] == ["first", "late"]
            assert rows[0].orderSeq < rows[1].orderSeq
            assert rows[0].revision == 6 and rows[0].content == {
                "text": "lower-arrival"
            }
        finally:
            if buffer is not None:
                await buffer.close()

    asyncio.run(asyncio.wait_for(run(), timeout=40))


@pytest.mark.parametrize("complete", [True, "true", None, 1])
def test_handler_never_treats_unsupported_complete_snapshot_as_partial_or_deletes(
    store, complete
):
    async def run():
        await upsert(store, NEW_ID)
        await persist(store, [entry(revision=3)])
        with pytest.raises(OpenCodeTimelineError, match="protected rebase"):
            await TimelineNotificationHandler(store).apply(
                connector_id="conn_a",
                method="timeline.sync",
                params={
                    "sessionId": NEW_ID,
                    "runtime": "opencode",
                    "runtimeId": RUNTIME_ID,
                    "items": [],
                    "complete": complete,
                },
            )
        assert (await store.timeline.read(NEW_ID))[0].revision == 3

    asyncio.run(run())


@pytest.mark.parametrize(
    "field, value",
    [("revision", True), ("revision", "2"), ("orderSeq", False), ("orderSeq", "3")],
)
def test_handler_rejects_json_bool_or_string_sequence_coercion(store, field, value):
    async def run():
        await upsert(store, NEW_ID)
        raw = entry().model_dump()
        raw[field] = value
        with pytest.raises(OpenCodeTimelineError, match="revision"):
            await TimelineNotificationHandler(store).apply(
                connector_id="conn_a",
                method="timeline.itemUpsert",
                params={
                    "sessionId": NEW_ID,
                    "runtime": "opencode",
                    "runtimeId": RUNTIME_ID,
                    "item": raw,
                },
            )
        assert not await store.timeline.read(NEW_ID)

    asyncio.run(run())


@pytest.mark.parametrize("buffered", [False, True])
@pytest.mark.parametrize("field", ["session", "runtime-id"])
@pytest.mark.parametrize("method", ["timeline.sync", "timeline.itemUpsert"])
def test_handler_does_not_rewrite_away_wrong_original_item_scope(
    store, field, method, buffered
):
    async def run():
        await upsert(store, NEW_ID)
        raw = entry().model_dump()
        if field == "session":
            raw["sessionId"] = "another-aa-session"
        else:
            raw["source"]["runtimeId"] = "rti_wrong"
        buffer = None
        if buffered:
            coordinator = RedisCoordinator()
            buffer = TimelineWriteBuffer(
                store, TimelineBroker(coordinator), coordinator
            )
        try:
            with pytest.raises(OpenCodeTimelineError, match="scope"):
                await TimelineNotificationHandler(
                    store, timeline_write_buffer=buffer
                ).apply(
                    connector_id="conn_a",
                    method=method,
                    params={
                        "sessionId": NEW_ID,
                        "runtime": "opencode",
                        "runtimeId": RUNTIME_ID,
                        **(
                            {"items": [raw]}
                            if method == "timeline.sync"
                            else {"item": raw}
                        ),
                    },
                )
            assert not await store.timeline.read(NEW_ID)
        finally:
            if buffer is not None:
                await buffer.close()

    asyncio.run(run())


def test_item_upsert_cannot_use_unrelated_empty_items_array_to_bypass_raw_validation(
    store,
):
    async def run():
        await upsert(store, NEW_ID)
        raw = entry().model_dump()
        raw["sessionId"] = "wrong-session"
        with pytest.raises(OpenCodeTimelineError, match="scope"):
            await TimelineNotificationHandler(store).apply(
                connector_id="conn_a",
                method="timeline.itemUpsert",
                params={
                    "sessionId": NEW_ID,
                    "runtime": "opencode",
                    "runtimeId": RUNTIME_ID,
                    "item": raw,
                    "items": [],
                },
            )
        assert not await store.timeline.read(NEW_ID)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["count", "bytes", "nan"])
def test_bounded_batch_rejection_never_partially_writes(store, kind):
    async def run():
        await upsert(store, NEW_ID)
        rows = (
            [entry(str(i), i) for i in range(101)]
            if kind == "count"
            else [
                entry(
                    content={"text": "中" * 180000 if kind == "bytes" else float("nan")}
                )
            ]
        )
        with pytest.raises(OpenCodeTimelineError, match="budget") as caught:
            await persist(store, rows)
        assert caught.value.__context__ is None
        assert not await store.timeline.read(NEW_ID)

    asyncio.run(run())


def test_actual_http_strict_receipts_durably_reject_stale_and_empty_complete_snapshot(
    tmp_path,
):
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

        def post(method, **payload):
            response = client.post(
                "/connector/ingest",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "notifications": [
                        {
                            "method": method,
                            "params": {
                                "sessionId": NEW_ID,
                                "runtime": "opencode",
                                "runtimeId": "opencode",
                                **payload,
                            },
                        }
                    ]
                },
            )
            assert response.status_code == 200, response.text
            return response.json()

        broker = client.app.state.timeline_broker
        queue = client.portal.call(broker.register, NEW_ID)
        assert (
            post("timeline.itemUpsert", item=entry("later", 2052, 3).model_dump())[
                "accepted"
            ]
            == 1
        )
        assert (
            post("timeline.sync", items=[entry("earlier", 0, 3).model_dump()])[
                "accepted"
            ]
            == 1
        )
        before = asyncio.run(value.timeline.read(NEW_ID))
        assert [row.orderSeq for row in before] == [0, 2052]
        # A client with an empty initial snapshot is already subscribed. A
        # durable HTTP receipt alone cannot fill its timeline.
        assert queue.qsize() == 2
        events = [json.loads(queue.get_nowait()) for _ in range(2)]
        assert [event["items"][0]["id"] for event in events] == ["later", "earlier"]
        assert [event["nextSeq"] for event in events] == [
            before[1].updatedSeq,
            before[0].updatedSeq,
        ]
        assert (
            post("timeline.sync", items=[entry("earlier", 0, 3).model_dump()])[
                "accepted"
            ]
            == 1
        )
        stale = post("timeline.itemUpsert", item=entry("earlier", 0, 2).model_dump())
        assert stale["accepted"] == 0 and len(stale["rejected"]) == 1
        empty = post("timeline.sync", items=[], complete=True)
        assert empty["accepted"] == 0 and len(empty["rejected"]) == 1
        assert asyncio.run(value.timeline.read(NEW_ID)) == before
        assert queue.empty()
        client.portal.call(broker.unregister, NEW_ID, queue)
