from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_notice_delivery import receipt
from test_opencode_identity import TARGET, MemoryKV, challenge, never_fetch
from test_opencode_pending_notices import (
    NATIVE,
    PATHS,
    change_reader_connection,
    responses,
)
from test_opencode_pending_notices import setup as read_setup

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import (
    NoticeOutboxIdentityConflict,
    NoticeOutboxResyncRequired,
    NoticeSnapshotNotReady,
)
from connector.runtimes.opencode import notice_sync as module
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityError, SourceTarget
from connector.runtimes.opencode.notice_sync import NoticeReconciler
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.server.runtime_host import ConnectorRuntimeHost


async def setup(*, values=None, read_hook=None, kv=None):
    events = []

    async def native_hook(index, identity, window):
        events.append(PATHS[index])
        if read_hook:
            await read_hook(index, identity, window)

    _, identity, source, window, client, _reader, requests = await read_setup(
        values=values, hook=native_hook
    )
    kv = kv or MemoryKV()
    state = SimpleNamespace(
        hook=None, outcomes=None, response=None, active=0, maximum=0, owner=None
    )
    sent = []

    async def deliver(items):
        state.active += 1
        state.maximum = max(state.maximum, state.active)
        try:
            events.append(items[0]["operation"])
            sent.append(copy.deepcopy(items))
            if items[0]["operation"] == "upsert":
                for item in items:
                    entry = (
                        kv.values[state.owner._key]["entries"][
                            item["notice"]["noticeId"]
                        ]
                        if isinstance(kv, MemoryKV)
                        else kv.get(state.owner._key)["entries"][
                            item["notice"]["noticeId"]
                        ]
                    )
                    assert entry["dirty"] and entry["deliveryId"] == item["deliveryId"]
            if state.hook:
                await state.hook(items)
            return (
                state.response
                if state.response is not None
                else receipt(items, outcomes=state.outcomes)["results"]
            )
        finally:
            state.active -= 1

    notifier, fallback = AsyncMock(), AsyncMock()
    base = ConnectorRuntimeHost(
        "conn_test",
        notifier,
        AsyncMock(),
        ingest_notifications=fallback,
        notice_delivery=deliver,
    )
    base._runtime_kv = kv
    host = RuntimeInstanceHost(
        base, RuntimeInstanceSpec("rti_fixture", "opencode", "Open")
    )
    args = {
        "client": client,
        "host": host,
        "identity": identity,
        "source": source,
        "window": window,
        "native_session_id": NATIVE,
        "runtime_id": "rti_fixture",
        "session_lock": asyncio.Lock(),
        "publication_lock": asyncio.Lock(),
    }
    sync = NoticeReconciler(**args)
    state.owner = sync
    return SimpleNamespace(
        kv=kv,
        identity=identity,
        source=source,
        window=window,
        client=client,
        sync=sync,
        args=args,
        state=state,
        sent=sent,
        events=events,
        requests=requests,
        notifier=notifier,
        fallback=fallback,
    )


def test_actual_client_outbox_scoped_host_receipts_and_snapshot_without_cleaning():
    async def run():
        s = await setup()
        with pytest.raises(NoticeSnapshotNotReady):
            s.sync.snapshot()
        async with s.client:
            ticket = s.window.begin_session(NATIVE)
            result = await s.sync.reconcile(ticket=ticket)
            snapshot = s.sync.snapshot()
            snapshot["notices"].clear()
            snapshot = s.sync.snapshot()
            assert len(snapshot["notices"]) == 2
        assert result.snapshot_ready
        assert result.delivery_requests == 3 and result.checkpointed_notices == 2
        assert result.permission_count == result.form_count == 1
        assert result.rejected_notices == result.superseded_notices == 0
        assert s.events == ["admit", "reset", *PATHS, "upsert"]
        assert snapshot["complete"] and len(snapshot["notices"]) == 2
        assert snapshot["scope"] == {
            "runtime": "opencode",
            "runtimeId": "rti_fixture",
            "sessionId": result.session_id,
            "sourceNamespace": s.args["host"].session_namespace,
        }
        assert all(not e["dirty"] for e in s.kv.values[s.sync._key]["entries"].values())
        assert s.window.is_current(ticket) and s.window.dirty_sessions == (NATIVE,)
        assert s.window.runtime_dirty
        assert "synthetic-private-default" not in json.dumps(s.kv.values)
        assert "fields" not in json.dumps(s.sent) and "resources" not in json.dumps(
            s.sent
        )
        s.notifier.assert_not_awaited()
        s.fallback.assert_not_awaited()

    asyncio.run(run())


def test_full_pending_disappearance_settles_old_ids_and_reappearance_conflicts():
    async def run():
        values = responses()
        s = await setup(values=values)
        async with s.client:
            first = await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            old = s.sync.snapshot()["notices"]
            values[:] = [{"data": []}, {"data": []}]
            second = await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            snapshot = s.sync.snapshot()
            assert first.snapshot_ready and second.snapshot_ready
            assert second.permission_count == second.form_count == 0
            assert second.checkpointed_notices == 2 and not snapshot["notices"]
            assert all(
                w["settled"] and w["revision"] == 2 for w in snapshot["watermarks"]
            )
            assert {w["noticeId"] for w in snapshot["watermarks"]} == {
                n["noticeId"] for n in old
            }
            values[:] = responses()
            with pytest.raises(NoticeOutboxIdentityConflict):
                await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync.snapshot()

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 65, 512])
def test_bounded_batches_and_request_counts(count):
    async def run():
        values = responses()
        permission = values[0]["data"][0]
        values[0]["data"] = [{**permission, "id": f"per_{i}"} for i in range(count)]
        values[1] = {"data": []}
        s = await setup(values=values)
        async with s.client:
            result = await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            snapshot = s.sync.snapshot()
        assert result.snapshot_ready and result.checkpointed_notices == count
        assert result.delivery_requests == 2 + (count + 63) // 64
        assert all(len(batch) <= 64 for batch in s.sent)
        assert len(snapshot["notices"]) == count

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["rejected", "superseded"])
def test_partial_ack_keeps_only_accepted_prefix_and_returns_not_ready(outcome):
    async def run():
        s = await setup()

        async def hook(items):
            if items[0]["operation"] == "upsert":
                s.state.outcomes = ["published", outcome]

        s.state.hook = hook
        async with s.client:
            result = await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        assert not result.snapshot_ready and result.checkpointed_notices == 1
        assert result.rejected_notices + result.superseded_notices == 1
        entries = s.kv.values[s.sync._key]["entries"]
        assert sum(e["dirty"] for e in entries.values()) == 1
        assert result.delivery_requests == 3
        with pytest.raises(NoticeSnapshotNotReady):
            s.sync.snapshot()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["admit", "reset", "upsert"])
@pytest.mark.parametrize(
    "change", ["event", "source", "invalidate", "network", "cancel", "bad_ack"]
)
def test_delivery_await_fences_before_checkpoint_and_further_network(stage, change):
    async def run():
        s = await setup()

        async def hook(items):
            if items[0]["operation"] != stage:
                return
            if change == "event":
                s.window.require_runtime_reconcile()
            elif change == "source":
                s.identity.fence()
            elif change == "invalidate":
                s.sync.invalidate()
            elif change == "network":
                raise RuntimeError("PRIVATE_CREDENTIAL")
            elif change == "cancel":
                raise asyncio.CancelledError()
            else:
                s.state.response = []

        s.state.hook = hook
        error = (
            asyncio.CancelledError
            if change == "cancel"
            else SourceIdentityError
            if change == "source"
            else OpenCodeCalibrationChanged
            if change in {"event", "invalidate"}
            else OpenCodeProjectionUnavailable
        )
        async with s.client:
            with pytest.raises(error) as caught:
                await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        assert "PRIVATE" not in str(caught.value) + repr(caught.value)
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert [batch[0]["operation"] for batch in s.sent] == [
            "admit",
            "reset",
            "upsert",
        ][: ["admit", "reset", "upsert"].index(stage) + 1]
        if stage != "upsert":
            assert s.requests == []
        else:
            assert all(e["dirty"] for e in s.kv.values[s.sync._key]["entries"].values())
        with pytest.raises(NoticeSnapshotNotReady):
            s.sync.snapshot()
        assert (
            not s.args["session_lock"].locked()
            and not s.args["publication_lock"].locked()
        )

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["admit", "reset", "upsert"])
@pytest.mark.parametrize("kind", ["client", "endpoint", "limits", "closed"])
def test_connection_change_during_host_await_does_not_checkpoint_old_receipt(
    stage, kind
):
    async def run():
        state = await setup()
        replacements, unexpected_requests = [], []
        persisted = None
        writes = None

        async def hook(items):
            nonlocal persisted, writes
            if items[0]["operation"] != stage:
                return
            persisted = copy.deepcopy(state.kv.values[state.sync._key])
            writes = state.kv.writes
            await change_reader_connection(
                state.sync._reader, kind, replacements, unexpected_requests
            )

        state.state.hook = hook
        try:
            with pytest.raises(OpenCodeCalibrationChanged) as caught:
                await state.sync.reconcile(ticket=state.window.begin_session(NATIVE))
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert persisted is not None
            assert state.kv.values[state.sync._key] == persisted
            assert state.kv.writes == writes
            operations = ["admit", "reset", "upsert"]
            assert [batch[0]["operation"] for batch in state.sent] == operations[
                : operations.index(stage) + 1
            ]
            assert state.requests == (list(PATHS) if stage == "upsert" else [])
            assert unexpected_requests == []
            if stage == "upsert":
                assert len(persisted["entries"]) == 2
                assert all(entry["dirty"] for entry in persisted["entries"].values())
            else:
                assert persisted["leaseId"] is None and persisted["entries"] == {}
            assert state.sync._attempt is None and state.sync._outbox.needs_resync
            with pytest.raises(NoticeSnapshotNotReady):
                state.sync.snapshot()
            assert not state.args["session_lock"].locked()
            assert not state.args["publication_lock"].locked()
        finally:
            for resource in (state.client, *replacements):
                await resource.aclose()
                assert resource._closed and not resource._responses

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["client", "endpoint", "limits", "closed"])
def test_completed_snapshot_is_revoked_when_original_connection_changes(kind):
    async def run():
        state = await setup()
        replacements, unexpected_requests = [], []
        try:
            result = await state.sync.reconcile(
                ticket=state.window.begin_session(NATIVE)
            )
            assert result.snapshot_ready
            before = copy.deepcopy(state.kv.values)
            writes = state.kv.writes
            await change_reader_connection(
                state.sync._reader, kind, replacements, unexpected_requests
            )
            with pytest.raises(OpenCodeCalibrationChanged):
                state.sync.snapshot()
            with pytest.raises(NoticeSnapshotNotReady):
                state.sync.snapshot()
            assert state.kv.values == before and state.kv.writes == writes
            assert all(
                not entry["dirty"]
                for entry in state.kv.values[state.sync._key]["entries"].values()
            )
            assert len(state.sent) == 3 and unexpected_requests == []
        finally:
            for resource in (state.client, *replacements):
                await resource.aclose()
                assert resource._closed and not resource._responses

    asyncio.run(run())


@pytest.mark.parametrize("index", [0, 1])
def test_owner_invalidate_during_get_blocks_following_native_or_delivery_requests(
    index,
):
    async def run():
        s = None

        async def hook(i, _identity, _window):
            if i == index:
                s.sync.invalidate()

        s = await setup(read_hook=hook)
        async with s.client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        assert s.requests == list(PATHS[: index + 1])
        assert len(s.sent) == 2 and s.sync._outbox.needs_resync

    asyncio.run(run())


def test_bad_tail_does_not_settle_previously_open_notices():
    async def run():
        values = responses()
        s = await setup(values=values)
        async with s.client:
            await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            values[:] = [{"data": []}, {"data": [None]}]
            with pytest.raises(OpenCodeProtocolError):
                await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        assert all(
            e["notice"]["status"] == "open" and e["revision"] == 1
            for e in s.kv.values[s.sync._key]["entries"].values()
        )
        assert [b[0]["operation"] for b in s.sent] == [
            "admit",
            "reset",
            "upsert",
            "admit",
            "reset",
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "change", ["invalidate", "event", "source", "clear_ticket", "new_ticket", "host"]
)
def test_snapshot_requires_original_completed_attempt_and_full_host_scope(change):
    async def run():
        s = await setup()
        ticket = s.window.begin_session(NATIVE)
        async with s.client:
            await s.sync.reconcile(ticket=ticket)
            if change == "invalidate":
                s.sync.invalidate()
            elif change == "event":
                s.window.require_runtime_reconcile()
            elif change == "source":
                s.identity.fence()
            elif change == "clear_ticket":
                assert s.window.mark_session_reconciled(ticket)
            elif change == "new_ticket":
                s.window.begin_session(NATIVE)
            else:
                s.sync._host = replace(
                    s.sync._host,
                    instance=RuntimeInstanceSpec("rti_other", "opencode", "Other"),
                )
            with pytest.raises(
                (
                    NoticeSnapshotNotReady,
                    SourceIdentityError,
                    OpenCodeCalibrationChanged,
                )
            ):
                s.sync.snapshot()
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync.snapshot()

    asyncio.run(run())


@pytest.mark.parametrize("cancel_waiter", [True, False])
def test_session_lock_waiter_never_invalidates_owner(cancel_waiter):
    async def run():
        s = await setup()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hook(items):
            if items[0]["operation"] == "admit":
                entered.set()
                await release.wait()

        s.state.hook = hook
        ticket = s.window.begin_session(NATIVE)
        async with s.client:
            owner = asyncio.create_task(s.sync.reconcile(ticket=ticket))
            await entered.wait()
            waiter = asyncio.create_task(s.sync.reconcile(ticket=replace(ticket)))
            await asyncio.sleep(0)
            attempt = s.sync._attempt
            if cancel_waiter:
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                assert s.sync._attempt is attempt
            release.set()
            assert (await owner).snapshot_ready
            if not cancel_waiter:
                with pytest.raises(OpenCodeCalibrationChanged):
                    await waiter
            assert s.sync._attempt is attempt and len(s.sync.snapshot()["notices"]) == 2

    asyncio.run(run())


def test_invalidate_while_waiting_publication_prevents_first_send():
    async def run():
        s = await setup()
        lock = s.args["publication_lock"]
        await lock.acquire()
        async with s.client:
            task = asyncio.create_task(
                s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            )
            await asyncio.sleep(0)
            s.sync.invalidate()
            lock.release()
            with pytest.raises(OpenCodeCalibrationChanged):
                await task
        assert s.sent == [] and s.requests == []

    asyncio.run(run())


def test_per_call_batch_limit_never_claims_snapshot_ready(monkeypatch):
    async def run():
        values = responses()
        p = values[0]["data"][0]
        values[0]["data"] = [{**p, "id": f"per_{i}"} for i in range(65)]
        values[1] = {"data": []}
        s = await setup(values=values)
        monkeypatch.setattr(module, "MAX_DRAIN_BATCHES", 1)
        async with s.client:
            result = await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        assert not result.snapshot_ready and result.checkpointed_notices == 64
        assert result.delivery_requests == 3
        with pytest.raises(NoticeSnapshotNotReady):
            s.sync.snapshot()

    asyncio.run(run())


def test_restart_reloads_intent_but_requires_new_native_reconcile(tmp_path):
    async def run():
        kv = JsonKeyValueStore(tmp_path / "notices.json")
        s = await setup(kv=kv)
        async with s.client:
            await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            old_ids = {n["noticeId"] for n in s.sync.snapshot()["notices"]}
            s.sync = NoticeReconciler(**s.args)
            s.state.owner = s.sync
            assert s.sync._outbox.needs_resync
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync.snapshot()
            result = await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            snapshot = s.sync.snapshot()
        assert result.snapshot_ready and result.checkpointed_notices == 2
        assert {n["noticeId"] for n in snapshot["notices"]} == old_ids
        assert all(n["revision"] == 1 for n in snapshot["notices"])

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["construct", "reconcile", "checkpoint"])
def test_local_kv_failure_sanitized_and_never_ready(stage):
    async def run():
        s = await setup()
        if stage == "construct":
            s.kv.get_error = True
            with pytest.raises(OpenCodeProjectionUnavailable) as caught:
                NoticeReconciler(**s.args)
        else:
            if stage == "reconcile":
                s.kv.set_error = True
            else:

                async def hook(items):
                    if items[0]["operation"] == "upsert":
                        s.kv.set_error = True

                s.state.hook = hook
            async with s.client:
                with pytest.raises(OpenCodeProjectionUnavailable) as caught:
                    await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync.snapshot()
        assert "secret" not in str(caught.value)
        assert caught.value.__context__ is None and caught.value.__cause__ is None

    asyncio.run(run())


def test_outbox_invalidate_is_io_free_and_requires_reconcile():
    async def run():
        s = await setup()
        async with s.client:
            await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        before = copy.deepcopy(s.kv.values)
        writes = s.kv.writes
        s.kv.set_error = True
        s.sync.invalidate()
        assert s.kv.values == before and s.kv.writes == writes
        assert s.sync._outbox.needs_resync
        with pytest.raises(NoticeSnapshotNotReady):
            s.sync._outbox.authoritative_snapshot()
        with pytest.raises(NoticeOutboxResyncRequired):
            await s.sync._outbox.drain()
        assert s.sync._attempt is None

    asyncio.run(run())


def test_new_source_uses_distinct_storage_and_never_inherits_old_identity():
    async def run():
        s = await setup()
        async with s.client:
            await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            old_sync = s.sync
            old_snapshot = old_sync.snapshot()
            old_state = copy.deepcopy(s.kv.values[old_sync._key])
            s.identity.fence()
            target = SourceTarget(
                TARGET.logical_source,
                ("replacement-startup", 124, TARGET.connection_generation[2], "2.2.5"),
            )
            request = await challenge(s.identity, target)
            source = await s.identity.calibrate(
                target,
                never_fetch,
                decision="new",
                confirmation=request.challenge_token,
            )
            s.args["source"] = source
            s.sync = s.state.owner = NoticeReconciler(**s.args)
            assert s.sync._key != old_sync._key
            assert s.sync._outbox.needs_resync
            result = await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            snapshot = s.sync.snapshot()
        assert result.snapshot_ready
        assert result.session_id != old_snapshot["scope"]["sessionId"]
        assert {n["noticeId"] for n in snapshot["notices"]}.isdisjoint(
            n["noticeId"] for n in old_snapshot["notices"]
        )
        assert s.kv.values[old_sync._key] == old_state
        with pytest.raises(SourceIdentityError):
            old_sync.snapshot()

    asyncio.run(run())


@pytest.mark.parametrize("yield_number", [1, 2, 3])
def test_each_yield_revokes_snapshot_and_preserves_accepted_facts(
    monkeypatch, yield_number
):
    async def run():
        s = await setup()
        count = 0
        real_sleep = asyncio.sleep

        async def sleep(delay):
            nonlocal count
            count += 1
            if count == yield_number:
                s.sync.invalidate()
            await real_sleep(delay)

        monkeypatch.setattr(module.asyncio, "sleep", sleep)
        async with s.client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        assert count == yield_number
        if yield_number > 1:
            assert all(
                not e["dirty"] for e in s.kv.values[s.sync._key]["entries"].values()
            )
        else:
            assert s.kv.values[s.sync._key]["entries"] == {}
        with pytest.raises(NoticeSnapshotNotReady):
            s.sync.snapshot()

    asyncio.run(run())


def test_capacity_failure_does_not_evict_old_open_or_partially_admit_new():
    async def run():
        values = responses()
        p = values[0]["data"][0]
        values[0]["data"] = [{**p, "id": f"per_{i}"} for i in range(512)]
        values[1] = {"data": []}
        s = await setup(values=values)
        async with s.client:
            await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            before = copy.deepcopy(s.kv.values[s.sync._key]["entries"])
            values[0]["data"] = [{**p, "id": "per_new"}]
            with pytest.raises(NoticeOutboxResyncRequired):
                await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        assert s.kv.values[s.sync._key]["entries"] == before
        assert len(s.sent) == 12  # 2 controls + 8 upsert batches + 2 controls.
        with pytest.raises(NoticeSnapshotNotReady):
            s.sync.snapshot()

    asyncio.run(run())


def test_cross_owner_publication_lock_serializes_only_explicit_requests():
    async def run():
        first, second = await setup(), await setup()
        second.args["publication_lock"] = first.args["publication_lock"]
        second.sync = second.state.owner = NoticeReconciler(**second.args)
        active = maximum = 0

        async def hook(_items):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0)
            active -= 1

        first.state.hook = second.state.hook = hook
        async with first.client, second.client:
            results = await asyncio.gather(
                *(
                    s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
                    for s in (first, second)
                )
            )
        assert all(r.snapshot_ready for r in results)
        assert maximum == 1 and not first.args["publication_lock"].locked()

    asyncio.run(run())


@pytest.mark.parametrize("shape", ["malformed", "over_capacity"])
def test_constructor_rejects_bad_persisted_state_with_fixed_safe_error(shape):
    async def run():
        s = await setup()
        async with s.client:
            await s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
        persisted = s.kv.values[s.sync._key]
        if shape == "malformed":
            persisted["entries"] = {
                "PRIVATE_NATIVE_CONTENT": {"invalid": "PRIVATE_VALUE"}
            }
        else:
            first = next(iter(persisted["entries"].values()))
            persisted["entries"] = {}
            for index in range(513):
                entry = copy.deepcopy(first)
                entry["notice"]["noticeId"] = f"fixture-{index}"
                persisted["entries"][f"fixture-{index}"] = entry
        before = copy.deepcopy(s.kv.values)
        with pytest.raises(OpenCodeProjectionUnavailable) as caught:
            NoticeReconciler(**s.args)
        assert "PRIVATE" not in repr(caught.value) + str(caught.value)
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert s.kv.values == before

    asyncio.run(run())


@pytest.mark.parametrize(
    "stage", ["admit", "reset", "upsert", "permission", "form", "publication_lock"]
)
def test_real_task_cancel_at_each_await_boundary_releases_attempt(stage):
    async def run():
        entered = asyncio.Event()

        async def read_hook(index, _identity, _window):
            if stage == ("permission", "form")[index]:
                entered.set()
                await asyncio.Event().wait()

        s = await setup(read_hook=read_hook)

        async def send_hook(items):
            if items[0]["operation"] == stage:
                entered.set()
                await asyncio.Event().wait()

        s.state.hook = send_hook
        lock = s.args["publication_lock"]
        if stage == "publication_lock":
            await lock.acquire()
        async with s.client:
            task = asyncio.create_task(
                s.sync.reconcile(ticket=s.window.begin_session(NATIVE))
            )
            if stage == "publication_lock":
                await asyncio.sleep(0)
            else:
                await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            if stage == "publication_lock":
                lock.release()
            assert task.cancelled() and not lock.locked()
            assert not s.args["session_lock"].locked() and not s.client._responses
            assert s.sync._attempt is None and s.sync._outbox.needs_resync
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync.snapshot()
            if stage == "upsert":
                assert all(
                    e["dirty"] for e in s.kv.values[s.sync._key]["entries"].values()
                )

    asyncio.run(run())
