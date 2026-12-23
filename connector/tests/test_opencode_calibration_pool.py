from __future__ import annotations

import asyncio
import copy
import gc
import json
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_notice_delivery import receipt
from test_opencode_client import fixture
from test_opencode_history_sync import message, page
from test_opencode_identity import TARGET, MemoryKV, admitted

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtime_protocol.notice_snapshot_contract import validate_notice_snapshot
from connector.runtimes.opencode.calibration_pool import (
    CalibrationPool,
    CalibrationPoolLimits,
    OpenCodeCalibrationCapacity,
)
from connector.runtimes.opencode.checkpoints import CHECKPOINT_KEY
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import OpenCodeHTTPError
from connector.runtimes.opencode.identity import (
    SOURCE_IDENTITY_KEY,
    SourceIdentityError,
)
from connector.runtimes.opencode.notice_storage import (
    OpenCodeNoticeStorageError,
)
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.timeline_index import TimelineIndex
from connector.runtimes.opencode.window import LiveEventWindow
from connector.server.runtime_host import ConnectorRuntimeHost

NATIVES = tuple(f"ses_{i}" for i in range(12))
METHODS = ("session.meta.upsert", "session.source.updated", "session.state.updated")
NOT_READY = (NoticeSnapshotNotReady, OpenCodeCalibrationChanged, SourceIdentityError)


async def setup(tmp_path, *, limits=None, pending=False):
    kv = JsonKeyValueStore(tmp_path / "pool-kv.json")
    kv.set("unrelated", {"must": "survive"})
    identity, source, _ = await admitted(kv)
    index = TimelineIndex(kv, identity, tmp_path / "索引.sqlite")
    index.initialize(source)
    state = SimpleNamespace(hook=None, meta_reject={}, http_failure={})
    events, reads, strict_sent, notice_sent = [], [], [], []
    counts = Counter()
    native_by_session = {
        identity.session_id(source, native): native for native in NATIVES
    }

    async def event(value):
        events.append(value)
        if state.hook:
            await state.hook(value)

    async def handle(request):
        assert request.method == "GET" and not await request.aread()
        path = request.url.path
        counts[path] += 1
        reads.append(path)
        if path == "/api/session/active":
            await event(("read", "*", "active"))
            return httpx.Response(200, json={"data": {}})
        pieces = path.removeprefix("/api/session/").split("/")
        native = pieces[0]
        assert native in NATIVES
        kind = pieces[1] if len(pieces) > 1 else "detail"
        await event(("read", native, kind))
        if kind == "detail":
            if native in state.http_failure:
                return httpx.Response(state.http_failure[native], json={})
            value = fixture("session.failed")["response"]["json"]
            value["data"]["id"] = native
        elif kind == "message":
            assert dict(request.url.params) == {"limit": "100", "order": "asc"}
            return httpx.Response(200, json=page(message(), message("msg_two")))
        elif kind == "inbox":
            value = {"data": []}
        elif kind in {"permission", "form"}:
            value = (
                fixture(
                    "permission.pending" if kind == "permission" else "forms.pending"
                )["response"]["json"]
                if pending
                else {"data": []}
            )
        else:
            pytest.fail(f"Unexpected native route kind {kind}")
        assert not request.url.query
        value = json.loads(json.dumps(value).replace("ses_fixture_a", native))
        return httpx.Response(200, json=value)

    client = OpenCodeClient(
        OpenCodeEndpoint(TARGET.connection_generation[2]),
        transport=httpx.MockTransport(handle),
    )

    async def strict(notifications):
        native = native_by_session[notifications[0]["params"]["sessionId"]]
        methods = tuple(item["method"] for item in notifications)
        for item in notifications:
            params = item["params"]
            assert params["runtime"] == "opencode" and params["runtimeId"] == "rti_pool"
            assert params["externalSessionId"] == native
        if methods == METHODS:
            row = next(
                row
                for row in kv.get(CHECKPOINT_KEY)["entries"]
                if row["sessionId"] == notifications[0]["params"]["sessionId"]
            )
            assert set(row["pending"]) == {"meta", "source", "state"}
        strict_sent.append(copy.deepcopy(notifications))
        await event(("strict", native, "meta" if methods == METHODS else "timeline"))
        reject = state.meta_reject.get(native) if methods == METHODS else None
        return {
            "accepted": len(notifications) - (reject is not None),
            "rejected": (
                [{"index": reject, "method": methods[reject], "code": "unavailable"}]
                if reject is not None
                else []
            ),
        }

    async def deliver(items):
        native = native_by_session[items[0]["sessionId"]]
        notice_sent.append(copy.deepcopy(items))
        await event(("notice", native, items[0]["operation"]))
        return receipt(items)["results"]

    notifier, fallback = AsyncMock(), AsyncMock()
    base = ConnectorRuntimeHost(
        "conn_pool",
        notifier,
        AsyncMock(),
        ingest_notifications=fallback,
        strict_ingest_notifications=strict,
        notice_delivery=deliver,
    )
    base._runtime_kv = kv
    host = RuntimeInstanceHost(
        base, RuntimeInstanceSpec("rti_pool", "opencode", "Pool")
    )
    window = LiveEventWindow()
    window.open()
    history_lock, publication_lock = asyncio.Lock(), asyncio.Lock()
    args = {
        "client": client,
        "index": index,
        "host": host,
        "identity": identity,
        "source": source,
        "window": window,
        "runtime_id": "rti_pool",
        "history_lock": history_lock,
        "publication_lock": publication_lock,
    }
    if limits is not None:
        args["limits"] = limits
    pool = CalibrationPool(**args)
    return SimpleNamespace(
        kv=kv,
        identity=identity,
        source=source,
        index=index,
        window=window,
        client=client,
        host=host,
        history_lock=history_lock,
        publication_lock=publication_lock,
        args=args,
        pool=pool,
        state=state,
        events=events,
        reads=reads,
        counts=counts,
        strict_sent=strict_sent,
        notice_sent=notice_sent,
        notifier=notifier,
        fallback=fallback,
    )


async def close(s, *, tasks=(), releases=()):
    for release in releases:
        release.set()
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await s.pool.close()
    await s.client.aclose()
    assert s.client._closed and not s.client._responses


async def spin_until(predicate):
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate(), "Pool did not reach expected event-loop state"


@pytest.mark.parametrize("pending", [False, True])
def test_pool_runs_real_owner_rest_host_and_persistent_notice_budget(tmp_path, pending):
    async def run():
        s = await setup(tmp_path, pending=pending)
        try:
            result = await s.pool.reconcile(NATIVES[0])
            assert result.ready
            await spin_until(lambda: s.pool.worker_count == s.pool.waiter_count == 0)
            assert s.pool.owner_count == 1
            snapshot = validate_notice_snapshot(s.pool.snapshot(NATIVES[0]))
            assert snapshot["scope"]["sessionId"] == result.session_id
            assert len(snapshot["notices"]) == (2 if pending else 0)
            assert s.counts[f"/api/session/{NATIVES[0]}"] == 1
            assert s.counts[f"/api/session/{NATIVES[0]}/message"] == 2
            assert s.window.runtime_dirty and s.window.dirty_sessions == ()
            assert not s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"]
            assert s.kv.get("unrelated") == {"must": "survive"}
            assert (
                len(
                    [
                        k
                        for k in s.kv.read_document()["values"]
                        if k.startswith("opencode.notices.")
                    ]
                )
                == 1
            )
            s.notifier.assert_not_awaited()
            s.fallback.assert_not_awaited()
        finally:
            await close(s)

    asyncio.run(run())


def test_same_session_singleflight_and_cancelled_waiter_does_not_cancel_worker(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                await release.wait()

        s.state.hook = hook
        callers = [asyncio.create_task(s.pool.reconcile(NATIVES[0])) for _ in range(8)]
        try:
            await asyncio.wait_for(reached.wait(), 5)
            assert s.pool.owner_count == s.pool.worker_count == 1
            assert s.pool.waiter_count == 8
            worker = s.pool._entries[NATIVES[0]].task
            callers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await callers[0]
            assert not worker.cancelled() and not worker.done()
            assert s.pool.waiter_count == 7
            release.set()
            results = await asyncio.gather(*callers[1:])
            assert all(result is results[0] for result in results)
            assert results[0].ready
            assert s.counts[f"/api/session/{NATIVES[0]}"] == 1
            await spin_until(lambda: s.pool.worker_count == s.pool.waiter_count == 0)
        finally:
            await close(s, tasks=callers, releases=(release,))

    asyncio.run(run())


def test_waiter_limit_includes_leader_and_rejection_creates_no_work(tmp_path):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                await release.wait()

        s.state.hook = hook
        callers = [asyncio.create_task(s.pool.reconcile(NATIVES[0])) for _ in range(32)]
        try:
            await asyncio.wait_for(reached.wait(), 5)
            assert s.pool.waiter_count == 32
            before = (list(s.events), s.window._serial, s.kv.path.read_bytes())
            for native in (NATIVES[0], NATIVES[1]):
                with pytest.raises(OpenCodeCalibrationCapacity):
                    await s.pool.reconcile(native)
            assert before == (list(s.events), s.window._serial, s.kv.path.read_bytes())
            assert s.pool.worker_count == s.pool.owner_count == 1
            release.set()
            assert all(result.ready for result in await asyncio.gather(*callers))
            assert s.pool.waiter_count == 0
        finally:
            await close(s, tasks=callers, releases=(release,))

    asyncio.run(run())


def test_all_four_busy_rejects_new_session_immediately_without_wait_queue(tmp_path):
    async def run():
        s = await setup(tmp_path)
        release = asyncio.Event()
        reached = set()

        async def hook(event):
            if event[0] == "read" and event[2] == "detail":
                reached.add(event[1])
                await release.wait()

        s.state.hook = hook
        callers = [
            asyncio.create_task(s.pool.reconcile(native)) for native in NATIVES[:4]
        ]
        try:
            await spin_until(lambda: len(reached) == 4)
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 4
            before = (s.window._serial, s.kv.path.read_bytes(), len(s.events))
            with pytest.raises(OpenCodeCalibrationCapacity):
                await s.pool.reconcile(NATIVES[4])
            assert before == (s.window._serial, s.kv.path.read_bytes(), len(s.events))
            assert s.pool.owner_count == s.pool.worker_count == 4
            release.set()
            assert all(result.ready for result in await asyncio.gather(*callers))
            assert s.pool.owner_count == 4
            await spin_until(lambda: s.pool.worker_count == s.pool.waiter_count == 0)
        finally:
            await close(s, tasks=callers, releases=(release,))

    asyncio.run(run())


def test_idle_lru_evicts_only_original_owner_without_deleting_notice_facts(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            for native in NATIVES[:4]:
                assert (await s.pool.reconcile(native)).ready
            await spin_until(lambda: s.pool.worker_count == 0)
            victim = s.pool._entries[NATIVES[0]].owner
            proof = victim._proof
            inventory = s.window.begin_inventory()
            persisted = copy.deepcopy(s.kv.read_document()["values"])
            assert (await s.pool.reconcile(NATIVES[4])).ready
            assert s.pool.owner_count == 4
            assert not s.window.is_sealed(proof)
            assert NATIVES[0] not in s.window.dirty_sessions
            assert s.window.is_current(inventory)
            with pytest.raises(NOT_READY):
                victim.snapshot()
            for native in NATIVES[1:5]:
                assert s.pool.snapshot(native)["complete"]
            remaining = s.kv.read_document()["values"]
            for key, value in persisted.items():
                if key.startswith("opencode.notices.") or key == "unrelated":
                    assert remaining[key] == value
            assert (
                len([key for key in remaining if key.startswith("opencode.notices.")])
                == 5
            )
            assert s.window.mark_inventory_reconciled(inventory)
            assert not s.window.runtime_dirty
        finally:
            await close(s)

    asyncio.run(run())


def test_revoke_retiring_worker_keeps_capacity_and_cannot_rebuild_same_key(tmp_path):
    async def run():
        s = await setup(tmp_path, limits=CalibrationPoolLimits(max_owners=1))
        reached, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await release.wait()
                    raise

        s.state.hook = hook
        caller = asyncio.create_task(s.pool.reconcile(NATIVES[0]))
        try:
            await asyncio.wait_for(reached.wait(), 5)
            original = s.pool._entries[NATIVES[0]]
            ticket = s.window._tickets[NATIVES[0]]
            before = (s.kv.path.read_bytes(), len(s.events), s.window._serial)
            s.pool.revoke(NATIVES[0])
            assert before == (s.kv.path.read_bytes(), len(s.events), s.window._serial)
            assert not s.window.is_current(ticket)
            await asyncio.wait_for(cancelling.wait(), 5)
            assert s.pool.worker_count == s.pool.owner_count == 1
            assert s.pool._entries[NATIVES[0]] is original
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.pool.reconcile(NATIVES[0])
            with pytest.raises(OpenCodeCalibrationCapacity):
                await s.pool.reconcile(NATIVES[1])
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[0])
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await caller
            await spin_until(lambda: s.pool.worker_count == s.pool.waiter_count == 0)
            s.state.hook = None
            assert (await s.pool.reconcile(NATIVES[0])).ready
            replacement = s.pool._entries[NATIVES[0]]
            assert replacement is not original
            original.owner.invalidate()
            assert s.pool.snapshot(NATIVES[0])["complete"]
        finally:
            await close(s, tasks=(caller,), releases=(release,))

    asyncio.run(run())


def test_revoke_idle_and_absent_session_are_io_free_and_precise(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            for native in NATIVES[:2]:
                assert (await s.pool.reconcile(native)).ready
            proof = s.pool._entries[NATIVES[0]].owner._proof
            before = (s.kv.path.read_bytes(), len(s.events), s.window._serial)
            s.pool.revoke(NATIVES[0])
            s.pool.revoke(NATIVES[0])
            s.pool.revoke(NATIVES[2])
            assert before == (s.kv.path.read_bytes(), len(s.events), s.window._serial)
            assert not s.window.is_sealed(proof)
            assert s.pool.snapshot(NATIVES[1])["complete"]
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[0])
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["success", "error"])
def test_all_waiters_may_cancel_but_worker_is_owned_and_exception_observed(
    tmp_path, outcome
):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        original_handler = loop.get_exception_handler()
        unhandled = []
        loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                await release.wait()

        s.state.hook = hook
        callers = [asyncio.create_task(s.pool.reconcile(NATIVES[0])) for _ in range(3)]
        try:
            await asyncio.wait_for(reached.wait(), 5)
            worker = s.pool._entries[NATIVES[0]].task
            for caller in callers:
                caller.cancel()
            await asyncio.gather(*callers, return_exceptions=True)
            assert s.pool.waiter_count == 0 and s.pool.worker_count == 1
            assert not worker.cancelled() and not worker.done()
            if outcome == "error":
                s.state.http_failure[NATIVES[0]] = 500
            release.set()
            await spin_until(
                lambda observed=worker: (
                    observed.done() and s.pool._entries[NATIVES[0]].task is None
                )
            )
            assert worker._log_traceback is False
            if outcome == "success":
                assert s.pool.snapshot(NATIVES[0])["complete"]
            else:
                with pytest.raises(NOT_READY):
                    s.pool.snapshot(NATIVES[0])
            del worker
            gc.collect()
            await asyncio.sleep(0)
            assert unhandled == []
            assert s.counts[f"/api/session/{NATIVES[0]}"] == 1
        finally:
            await close(s, tasks=callers, releases=(release,))
            loop.set_exception_handler(original_handler)

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["not_ready", "error"])
def test_failed_calibration_is_not_automatically_retried(tmp_path, outcome):
    async def run():
        s = await setup(tmp_path)
        try:
            if outcome == "not_ready":
                s.state.meta_reject[NATIVES[0]] = 1
                result = await s.pool.reconcile(NATIVES[0])
                assert not result.ready and result.reason == "meta_incomplete"
            else:
                s.state.http_failure[NATIVES[0]] = 500
                with pytest.raises(OpenCodeHTTPError):
                    await s.pool.reconcile(NATIVES[0])
            await spin_until(lambda: s.pool.worker_count == s.pool.waiter_count == 0)
            count = len(s.events)
            for _ in range(10):
                await asyncio.sleep(0)
            assert len(s.events) == count
            assert s.counts[f"/api/session/{NATIVES[0]}"] == 1
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[0])
            s.state.meta_reject.clear()
            s.state.http_failure.clear()
            assert (await s.pool.reconcile(NATIVES[0])).ready
            assert s.counts[f"/api/session/{NATIVES[0]}"] == 2
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["reset", "close"])
def test_cleanup_is_owned_shielded_and_admission_stays_closed_until_finished(
    tmp_path, operation
):
    async def run():
        s = await setup(tmp_path)
        reached, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await release.wait()
                    raise

        s.state.hook = hook
        caller = asyncio.create_task(s.pool.reconcile(NATIVES[0]))
        cleanup_caller = None
        try:
            await asyncio.wait_for(reached.wait(), 5)
            epoch = s.window.epoch
            cleanup_caller = asyncio.create_task(getattr(s.pool, operation)())
            await asyncio.wait_for(cancelling.wait(), 5)
            owned_cleanup = s.pool._cleanup_task
            assert owned_cleanup is not None and not owned_cleanup.done()
            assert s.pool.worker_count == 1 and s.pool.waiter_count == 1
            cleanup_caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cleanup_caller
            assert not owned_cleanup.cancelled() and not owned_cleanup.done()
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.pool.reconcile(NATIVES[1])
            assert s.pool.waiter_count == 1
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await caller
            await asyncio.shield(owned_cleanup)
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
            assert not s.client._closed and not s.client._responses
            assert (
                s.window.connected
                and s.window.epoch == epoch
                and s.window.runtime_dirty
            )
            assert NATIVES[0] in s.window.dirty_sessions
            s.state.hook = None
            if operation == "reset":
                assert (await s.pool.reconcile(NATIVES[1])).ready
            else:
                with pytest.raises(OpenCodeCalibrationChanged):
                    await s.pool.reconcile(NATIVES[1])
                with pytest.raises(OpenCodeCalibrationChanged):
                    await s.pool.reset()
                with pytest.raises(OpenCodeCalibrationChanged):
                    await s.pool.reconcile(NATIVES[1])
        finally:
            await close(
                s,
                tasks=tuple(t for t in (caller, cleanup_caller) if t is not None),
                releases=(release,),
            )

    asyncio.run(run())


def test_close_upgrades_in_progress_reset_without_reopening_pool(tmp_path):
    async def run():
        s = await setup(tmp_path)
        reached, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await release.wait()
                    raise

        s.state.hook = hook
        caller = asyncio.create_task(s.pool.reconcile(NATIVES[0]))
        resets = []
        try:
            await asyncio.wait_for(reached.wait(), 5)
            resets.append(asyncio.create_task(s.pool.reset()))
            await asyncio.wait_for(cancelling.wait(), 5)
            owned = s.pool._cleanup_task
            resets.extend(
                [
                    asyncio.create_task(s.pool.reset()),
                    asyncio.create_task(s.pool.close()),
                ]
            )
            await asyncio.sleep(0)
            assert s.pool._cleanup_task is owned
            release.set()
            await asyncio.gather(*resets)
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.pool.reconcile(NATIVES[1])
        finally:
            await close(s, tasks=(caller, *resets), releases=(release,))

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,ceiling",
    [("max_owners", 4), ("max_waiters", 32), ("snapshot_bytes", 256 * 1024)],
)
@pytest.mark.parametrize("kind", ["bool", "zero", "negative", "float", "above"])
def test_pool_limits_only_allow_positive_integer_downscaling(field, ceiling, kind):
    value = {
        "bool": True,
        "zero": 0,
        "negative": -1,
        "float": 1.5,
        "above": ceiling + 1,
    }[kind]
    with pytest.raises(ValueError):
        CalibrationPoolLimits(**{field: value})


def test_lower_owner_waiter_and_snapshot_bounds_are_applied_to_real_workers(tmp_path):
    async def run():
        s = await setup(
            tmp_path,
            limits=CalibrationPoolLimits(max_owners=1, max_waiters=1, snapshot_bytes=1),
        )
        try:
            result = await s.pool.reconcile(NATIVES[0])
            assert not result.ready and result.reason == "snapshot_capacity"
            assert result.notice_snapshot_ready
            assert s.pool.owner_count == 1
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[0])
            assert NATIVES[0] in s.window.dirty_sessions
            assert s.pool.worker_count == s.pool.waiter_count == 0
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("field", ["history_lock", "publication_lock", "same_lock"])
def test_pool_requires_distinct_real_runtime_owned_locks(tmp_path, field):
    async def run():
        s = await setup(tmp_path)
        args = dict(s.args)
        if field == "same_lock":
            args["history_lock"] = args["publication_lock"]
        else:
            args[field] = None
        try:
            with pytest.raises(ValueError):
                CalibrationPool(**args)
            assert s.reads == [] and s.pool.owner_count == 0
        finally:
            await close(s)

    asyncio.run(run())


def test_pool_requires_original_real_json_store_and_does_not_replace_host_store(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path)
        original = s.host.base._runtime_kv
        try:
            assert s.host.runtime_kv is s.kv
            s.host.base._runtime_kv = MemoryKV()
            with pytest.raises(TypeError):
                CalibrationPool(**s.args)
            s.host.base._runtime_kv = original
            assert (await s.pool.reconcile(NATIVES[0])).ready
            assert s.host.runtime_kv is original
            assert (
                s.pool._entries[NATIVES[0]].owner._notices._outbox._store
                is s.pool._notice_store
            )
            assert s.kv.get(CHECKPOINT_KEY) is not None
        finally:
            s.host.base._runtime_kv = original
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "native", [None, 1, "", "../ses_bad", "ses_a/b", "ses_a?secret"]
)
def test_invalid_session_never_admits_owner_or_consumes_waiter_budget(tmp_path, native):
    async def run():
        s = await setup(tmp_path)
        try:
            before = (s.kv.path.read_bytes(), s.window._serial)
            with pytest.raises(RuntimeInvalidRequestError):
                await s.pool.reconcile(native)
            with pytest.raises(RuntimeInvalidRequestError):
                s.pool.snapshot(native)
            with pytest.raises(RuntimeInvalidRequestError):
                s.pool.revoke(native)
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
            assert s.reads == []
            assert before == (s.kv.path.read_bytes(), s.window._serial)
        finally:
            await close(s)

    asyncio.run(run())


def test_snapshot_never_admits_or_restarts_and_returns_detached_value(tmp_path):
    async def run():
        s = await setup(tmp_path, pending=True)
        try:
            before = (s.kv.path.read_bytes(), s.window._serial)
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[0])
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
            assert before == (s.kv.path.read_bytes(), s.window._serial)
            assert (await s.pool.reconcile(NATIVES[0])).ready
            original = s.pool.snapshot(NATIVES[0])
            value = s.pool.snapshot(NATIVES[0])
            value["notices"].clear()
            value["scope"]["runtimeId"] = "changed"
            reads = len(s.reads)
            assert s.pool.snapshot(NATIVES[0]) == original
            assert len(s.reads) == reads
            assert s.pool.worker_count == 0
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["reset", "close"])
def test_idle_cleanup_invalidates_every_resident_cache_without_owning_dependencies(
    tmp_path, operation
):
    async def run():
        s = await setup(tmp_path)
        try:
            for native in NATIVES[:4]:
                assert (await s.pool.reconcile(native)).ready
            owners = [entry.owner for entry in s.pool._entries.values()]
            proofs = [owner._proof for owner in owners]
            before = (s.kv.path.read_bytes(), s.window.epoch, len(s.events))
            await getattr(s.pool, operation)()
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
            assert before == (s.kv.path.read_bytes(), s.window.epoch, len(s.events))
            assert (
                s.window.runtime_dirty and s.window.connected and not s.client._closed
            )
            assert all(not s.window.is_sealed(proof) for proof in proofs)
            for owner in owners:
                with pytest.raises(NOT_READY):
                    owner.snapshot()
        finally:
            await close(s)

    asyncio.run(run())


def test_all_owners_share_one_budget_and_capacity_keeps_older_persisted_facts(tmp_path):
    async def run():
        s = await setup(tmp_path, limits=CalibrationPoolLimits(max_owners=1))
        try:
            document = s.kv.read_document()
            for number in range(1023):
                document["values"][f"opencode.notices.{number:064x}"] = {
                    "generation": "old-source-generation",
                    "facts": {"settled-id": {"revision": 1, "settled": True}},
                }
            s.kv.write_document(document)
            assert (await s.pool.reconcile(NATIVES[0])).ready
            original_key = s.pool._entries[NATIVES[0]].owner._notices._key
            original_value = s.kv.get(original_key)
            deliveries = len(s.notice_sent)
            with pytest.raises(
                (OpenCodeNoticeStorageError, OpenCodeProjectionUnavailable)
            ):
                await s.pool.reconcile(NATIVES[1])
            assert s.kv.get(original_key) == original_value
            assert len(s.notice_sent) == deliveries
            assert s.pool.owner_count == 1
            assert (
                s.pool._entries[NATIVES[1]].owner._notices._outbox._store
                is s.pool._notice_store
            )
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[1])
            assert s.window.runtime_dirty
            assert NATIVES[1] in s.window.dirty_sessions
            assert s.kv.get("unrelated") == {"must": "survive"}
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["admission", "snapshot"])
@pytest.mark.parametrize("kind", ["malformed_key", "nonobject", "over_count"])
def test_pool_reloads_all_generations_before_admission_or_snapshot(
    tmp_path, phase, kind
):
    async def run():
        s = await setup(tmp_path)
        try:
            if phase == "snapshot":
                assert (await s.pool.reconcile(NATIVES[0])).ready
            document = s.kv.read_document()
            if kind == "malformed_key":
                document["values"]["opencode.notices.not-hex"] = {"old": "generation"}
            elif kind == "nonobject":
                document["values"]["opencode.notices." + "f" * 64] = []
            else:
                for number in range(1025):
                    document["values"][f"opencode.notices.{number:064x}"] = {
                        "scope": {"runtimeId": "prior-runtime"},
                        "generation": "prior-generation",
                        "facts": {"settled-id": {"revision": 1, "settled": True}},
                    }
            s.kv.write_document(document)
            before = (s.kv.path.read_bytes(), len(s.events), s.window._serial)
            with pytest.raises(OpenCodeNoticeStorageError) as caught:
                if phase == "admission":
                    await s.pool.reconcile(NATIVES[1])
                else:
                    s.pool.snapshot(NATIVES[0])
            assert caught.value.capacity is (kind == "over_count")
            assert before == (s.kv.path.read_bytes(), len(s.events), s.window._serial)
            assert s.pool.worker_count == s.pool.waiter_count == 0
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["admission", "snapshot"])
@pytest.mark.parametrize(
    "kind",
    [
        "endpoint",
        "limits",
        "host",
        "kv",
        "source",
        "history_lock",
        "publication_lock",
        "pool_limits",
        "store_limits",
    ],
)
def test_pool_binding_cannot_be_replaced_even_with_equal_valued_objects(
    tmp_path, phase, kind
):
    async def run():
        s = await setup(tmp_path)
        try:
            if phase == "snapshot":
                assert (await s.pool.reconcile(NATIVES[0])).ready
            if kind == "endpoint":
                s.client._endpoint = replace(s.client.endpoint)
            elif kind == "limits":
                s.client.limits = replace(s.client.limits)
            elif kind == "host":
                s.pool._host = replace(s.host)
            elif kind == "kv":
                s.host.base._runtime_kv = JsonKeyValueStore(s.kv.path)
            elif kind == "source":
                s.pool._source = replace(s.source)
            elif kind in {"history_lock", "publication_lock"}:
                setattr(s.pool, f"_{kind}", asyncio.Lock())
            elif kind == "pool_limits":
                s.pool.limits = replace(s.pool.limits)
            else:
                s.pool._notice_store.limits = replace(s.pool._notice_store.limits)
            before = (s.kv.path.read_bytes(), len(s.events), s.window._serial)
            expected = (
                OpenCodeNoticeStorageError
                if kind == "store_limits"
                else (OpenCodeCalibrationChanged, ValueError)
            )
            with pytest.raises(expected):
                if phase == "admission":
                    await s.pool.reconcile(NATIVES[1])
                else:
                    s.pool.snapshot(NATIVES[0])
            assert before == (s.kv.path.read_bytes(), len(s.events), s.window._serial)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("action", ["revoke", "scope"])
def test_waiter_rechecks_after_worker_done_before_delivering_old_ready(
    tmp_path, action
):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                await release.wait()

        s.state.hook = hook
        caller = asyncio.create_task(s.pool.reconcile(NATIVES[0]))
        try:
            await asyncio.wait_for(reached.wait(), 5)
            worker = s.pool._entries[NATIVES[0]].task

            def revoke_after_completion(_task):
                if action == "revoke":
                    s.pool.revoke(NATIVES[0])
                else:
                    s.client._endpoint = replace(s.client.endpoint)

            # Worker -> pool done callback -> shield completion -> this callback
            # -> caller resumes. The owner was ready but authority is now stale.
            worker.add_done_callback(revoke_after_completion)
            release.set()
            with pytest.raises(OpenCodeCalibrationChanged):
                await caller
            assert s.pool.waiter_count == 0
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[0])
        finally:
            await close(s, tasks=(caller,), releases=(release,))

    asyncio.run(run())


@pytest.mark.parametrize(
    "operation", ["reconcile", "snapshot", "revoke", "reset", "close"]
)
@pytest.mark.parametrize("busy", [False, True])
def test_foreign_loop_controls_reject_before_any_pool_or_window_mutation(
    tmp_path, operation, busy
):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()
        callers = []

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                await release.wait()

        try:
            if busy:
                s.state.hook = hook
                callers.append(asyncio.create_task(s.pool.reconcile(NATIVES[0])))
                await asyncio.wait_for(reached.wait(), 5)
            else:
                assert (await s.pool.reconcile(NATIVES[0])).ready
            entry = s.pool._entries[NATIVES[0]]
            original = (
                s.pool.owner_count,
                s.pool.worker_count,
                s.pool.waiter_count,
                s.pool._generation,
                s.pool._closed,
                s.pool._accepting,
                s.pool._cleanup_task,
                entry.revoked,
                entry.owner._generation,
                s.window._serial,
                s.window.epoch,
                s.kv.path.read_bytes(),
                list(s.events),
            )

            async def foreign():
                with pytest.raises(ValueError):
                    if operation in {"reconcile", "reset", "close"}:
                        method = getattr(s.pool, operation)
                        await (
                            method(NATIVES[0]) if operation == "reconcile" else method()
                        )
                    else:
                        getattr(s.pool, operation)(NATIVES[0])

            await asyncio.to_thread(lambda: asyncio.run(foreign()))
            assert original == (
                s.pool.owner_count,
                s.pool.worker_count,
                s.pool.waiter_count,
                s.pool._generation,
                s.pool._closed,
                s.pool._accepting,
                s.pool._cleanup_task,
                entry.revoked,
                entry.owner._generation,
                s.window._serial,
                s.window.epoch,
                s.kv.path.read_bytes(),
                list(s.events),
            )
            release.set()
            if busy:
                assert (await callers[0]).ready
            assert s.pool.snapshot(NATIVES[0])["complete"]
        finally:
            await close(s, tasks=callers, releases=(release,))

    asyncio.run(run())


def test_repeated_revoke_reset_close_cannot_recancel_worker_cleanup(tmp_path):
    async def run():
        s = await setup(tmp_path)
        reached, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await release.wait()
                    raise

        s.state.hook = hook
        caller = asyncio.create_task(s.pool.reconcile(NATIVES[0]))
        controls = []
        try:
            await asyncio.wait_for(reached.wait(), 5)
            worker = s.pool._entries[NATIVES[0]].task
            s.pool.revoke(NATIVES[0])
            await asyncio.wait_for(cancelling.wait(), 5)
            assert worker.cancelling() == 1 and not worker.done()
            s.pool.revoke(NATIVES[0])
            controls.append(asyncio.create_task(s.pool.reset()))
            await asyncio.sleep(0)
            owned = s.pool._cleanup_task
            controls.append(asyncio.create_task(s.pool.close()))
            await asyncio.sleep(0)
            assert worker.cancelling() == 1 and not worker.done()
            assert s.pool._cleanup_task is owned and not owned.done()
            assert s.pool.worker_count == s.pool.owner_count == 1
            release.set()
            await asyncio.gather(*controls)
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
        finally:
            await close(s, tasks=(caller, *controls), releases=(release,))

    asyncio.run(run())


def test_ready_waiter_cannot_borrow_new_attempt_started_in_worker_done_callback(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()
        later_reached, later_release = asyncio.Event(), asyncio.Event()
        rounds = 0

        async def hook(event):
            nonlocal rounds
            if event == ("read", NATIVES[0], "detail"):
                rounds += 1
                if rounds == 1:
                    reached.set()
                    await release.wait()
                else:
                    later_reached.set()
                    await later_release.wait()

        s.state.hook = hook
        callers = [asyncio.create_task(s.pool.reconcile(NATIVES[0]))]
        try:
            await asyncio.wait_for(reached.wait(), 5)
            worker = s.pool._entries[NATIVES[0]].task

            def start_new_attempt(_task):
                # Eager startup runs the replacement's real begin/read boundary
                # before the already-scheduled old waiter resumes.
                loop = asyncio.get_running_loop()
                old_factory = loop.get_task_factory()
                loop.set_task_factory(asyncio.eager_task_factory)
                try:
                    callers.append(asyncio.create_task(s.pool.reconcile(NATIVES[0])))
                finally:
                    loop.set_task_factory(old_factory)

            worker.add_done_callback(start_new_attempt)
            release.set()
            with pytest.raises(OpenCodeCalibrationChanged):
                await callers[0]
            await asyncio.wait_for(later_reached.wait(), 5)
            assert s.pool.worker_count == 1
            with pytest.raises(NOT_READY):
                s.pool.snapshot(NATIVES[0])
            later_release.set()
            assert (await callers[1]).ready
            assert s.pool.snapshot(NATIVES[0])["complete"]
        finally:
            await close(s, tasks=callers, releases=(release, later_release))

    asyncio.run(run())


def test_reset_does_not_zero_old_waiter_allowance_before_their_finally(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path, limits=CalibrationPoolLimits(max_waiters=2))
        reached, release = asyncio.Event(), asyncio.Event()
        old_waiters_held, release_waiters = asyncio.Event(), asyncio.Event()
        actual_shield = asyncio.shield
        worker = None
        held = 0

        async def held_shield(awaitable):
            nonlocal held
            try:
                return await actual_shield(awaitable)
            except asyncio.CancelledError:
                if awaitable is worker:
                    held += 1
                    if held == 2:
                        old_waiters_held.set()
                    await release_waiters.wait()
                raise

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                await release.wait()

        monkeypatch.setattr(asyncio, "shield", held_shield)
        s.state.hook = hook
        callers = [asyncio.create_task(s.pool.reconcile(NATIVES[0])) for _ in range(2)]
        try:
            await asyncio.wait_for(reached.wait(), 5)
            worker = s.pool._entries[NATIVES[0]].task
            await s.pool.reset()
            await asyncio.wait_for(old_waiters_held.wait(), 5)
            assert s.pool.owner_count == s.pool.worker_count == 0
            assert s.pool.waiter_count == 2
            before = (s.window._serial, len(s.events), s.kv.path.read_bytes())
            with pytest.raises(OpenCodeCalibrationCapacity):
                await s.pool.reconcile(NATIVES[1])
            assert before == (s.window._serial, len(s.events), s.kv.path.read_bytes())
            release_waiters.set()
            results = await asyncio.gather(*callers, return_exceptions=True)
            assert all(isinstance(result, asyncio.CancelledError) for result in results)
            assert s.pool.waiter_count == 0
            s.state.hook = None
            assert (await s.pool.reconcile(NATIVES[1])).ready
            assert s.pool.waiter_count == 0
        finally:
            await close(s, tasks=callers, releases=(release, release_waiters))

    asyncio.run(run())


def test_handoff_reaps_other_sessions_completed_worker_before_capacity(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path, limits=CalibrationPoolLimits(max_owners=1))
        actual_done = s.pool._done
        delayed = []

        def delay_first_done(native, entry, task):
            if not delayed:
                delayed.append((native, entry, task))
            else:
                actual_done(native, entry, task)

        monkeypatch.setattr(s.pool, "_done", delay_first_done)
        try:
            await s.pool.submit_state(NATIVES[0], force=True)
            assert delayed and s.pool._entries[NATIVES[0]].task.done()
            second = s.pool.submit_state(NATIVES[1], force=True)
            actual_done(*delayed[0])
            assert s.pool._entries[NATIVES[1]].task is second
            assert s.pool.worker_count == 1
            await second
            assert list(s.pool._entries) == [NATIVES[1]]
        finally:
            await close(s)

    asyncio.run(run())


def test_admission_reaps_done_task_and_stale_callback_cannot_clear_new_worker(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path)
        actual_done = s.pool._done
        delayed = []
        reached, release = asyncio.Event(), asyncio.Event()
        reads = 0

        def delay_first_done(native, entry, task):
            if not delayed:
                delayed.append((native, entry, task))
                return
            actual_done(native, entry, task)

        async def hook(event):
            nonlocal reads
            if event == ("read", NATIVES[0], "detail"):
                reads += 1
                if reads == 2:
                    reached.set()
                    await release.wait()

        monkeypatch.setattr(s.pool, "_done", delay_first_done)
        s.state.hook = hook
        callers = []
        try:
            assert (await s.pool.reconcile(NATIVES[0])).ready
            assert len(delayed) == 1
            old_native, old_entry, old_task = delayed[0]
            assert old_task.done() and old_entry.task is old_task
            callers.append(asyncio.create_task(s.pool.reconcile(NATIVES[0])))
            await asyncio.wait_for(reached.wait(), 5)
            new_worker = s.pool._entries[NATIVES[0]].task
            assert new_worker is not old_task and not new_worker.done()
            actual_done(old_native, old_entry, old_task)
            assert s.pool._entries[NATIVES[0]].task is new_worker
            assert s.pool.worker_count == 1
            release.set()
            assert (await callers[0]).ready
            assert s.pool.snapshot(NATIVES[0])["complete"]
        finally:
            await close(s, tasks=callers, releases=(release,))

    asyncio.run(run())


def test_snapshot_access_updates_idle_lru_without_revoking_other_clean_proofs(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            for native in NATIVES[:4]:
                assert (await s.pool.reconcile(native)).ready
            protected = s.pool._entries[NATIVES[0]].owner._proof
            victim = s.pool._entries[NATIVES[1]].owner._proof
            assert s.pool.snapshot(NATIVES[0])["complete"]
            assert (await s.pool.reconcile(NATIVES[4])).ready
            assert NATIVES[1] not in s.pool._entries
            assert s.window.is_sealed(protected) and not s.window.is_sealed(victim)
            assert s.window.dirty_sessions == ()
            assert s.pool.snapshot(NATIVES[0])["complete"]
        finally:
            await close(s)

    asyncio.run(run())


def test_release_cache_refuses_inflight_owner_without_mutating_original_attempt(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", NATIVES[0], "detail"):
                reached.set()
                await release.wait()

        s.state.hook = hook
        caller = asyncio.create_task(s.pool.reconcile(NATIVES[0]))
        try:
            await asyncio.wait_for(reached.wait(), 5)
            owner = s.pool._entries[NATIVES[0]].owner
            ticket = s.window._tickets[NATIVES[0]]
            before = (owner._generation, s.window._serial, s.kv.path.read_bytes())
            with pytest.raises(OpenCodeCalibrationChanged):
                owner.release_cache()
            assert before == (
                owner._generation,
                s.window._serial,
                s.kv.path.read_bytes(),
            )
            assert s.window.is_current(ticket)
            release.set()
            assert (await caller).ready
            assert s.pool.snapshot(NATIVES[0])["complete"]
        finally:
            await close(s, tasks=(caller,), releases=(release,))

    asyncio.run(run())


@pytest.mark.parametrize("idle_owner", [False, True])
def test_eager_factory_empty_or_idle_cleanup_never_reinstalls_finished_cleanup_task(
    tmp_path, idle_owner
):
    async def run():
        s = await setup(tmp_path)
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        try:
            if idle_owner:
                assert (await s.pool.reconcile(NATIVES[0])).ready
            loop.set_task_factory(asyncio.eager_task_factory)
            await s.pool.reset()
            assert s.pool._cleanup_task is None
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
            await s.pool.reset()
            assert s.pool._cleanup_task is None
            assert (await s.pool.reconcile(NATIVES[1])).ready
            await s.pool.close()
            assert s.pool._cleanup_task is None
            await s.pool.close()
            assert s.pool._cleanup_task is None
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.pool.reset()
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.pool.reconcile(NATIVES[1])
        finally:
            loop.set_task_factory(original_factory)
            await close(s)

    asyncio.run(run())
