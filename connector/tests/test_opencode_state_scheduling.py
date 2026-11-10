from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, replace
from unittest.mock import AsyncMock

import pytest
from test_opencode_calibration_pool import (
    METHODS,
    NATIVES,
    close,
    setup,
    spin_until,
)
from test_opencode_timeline_index import layout

from connector.runtime_protocol import SessionState
from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtimes.opencode.calibration_pool import (
    CalibrationPoolLimits,
    OpenCodeCalibrationCapacity,
)
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.session_calibration import MAX_CACHED_STATE_BYTES
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.timeline_index import OpenCodeIndexError
from connector.runtimes.opencode.window import LiveEventWindow


def change(window, native=NATIVES[0]):
    window.append({"type": "session.text.delta", "data": {}}, session_id=native)


def test_release_ticket_is_original_cas_not_history_or_inventory_completion():
    window, foreign = LiveEventWindow(), LiveEventWindow()
    window.open()
    foreign.open()
    clean = window.seal_session(window.begin_session(NATIVES[1]))
    ticket = window.begin_session(NATIVES[0])
    inventory = window.begin_inventory()
    before = (
        window.epoch,
        window.runtime_dirty,
        window.dirty_sessions,
        window.buffered_events,
        window.clean_proof_count,
    )
    assert not window.release_session_ticket(replace(ticket))
    assert not window.release_session_ticket(foreign.begin_session(NATIVES[0]))
    assert not window.release_session_ticket(inventory)
    assert not window.release_session_ticket(None)
    assert window.release_session_ticket(ticket)
    assert not window.release_session_ticket(ticket)
    assert window.is_current(inventory) and window.is_sealed(clean)
    assert before == (
        window.epoch,
        window.runtime_dirty,
        window.dirty_sessions,
        window.buffered_events,
        window.clean_proof_count,
    )
    successor = window.begin_session(NATIVES[0])
    assert not window.release_session_ticket(ticket)
    assert window.is_current(successor)
    proof = window.seal_session(successor)
    assert not window.release_session_ticket(successor)
    assert window.is_sealed(proof)


@pytest.mark.parametrize("pending", [False, True])
def test_state_worker_only_five_rest_and_three_strict_acks(tmp_path, pending):
    async def run():
        s = await setup(tmp_path, pending=pending)
        try:
            inventory = s.window.begin_inventory()
            task = s.pool.submit_state(NATIVES[0])
            assert isinstance(task, asyncio.Task)
            assert task is s.pool._entries[NATIVES[0]].task
            assert s.pool._entries[NATIVES[0]].kind == "state"
            assert await task is None
            await spin_until(lambda: s.pool.worker_count == 0)
            assert len(s.reads) == 5
            assert not any(path.endswith("/message") for path in s.reads)
            assert len(s.strict_sent) == 1
            assert tuple(item["method"] for item in s.strict_sent[0]) == METHODS
            assert not s.notice_sent
            assert s.window.ticket_count == s.window.clean_proof_count == 0
            assert s.window.dirty_sessions == (NATIVES[0],)
            assert s.window.runtime_dirty and s.window.is_current(inventory)
            owner = s.pool._entries[NATIVES[0]].owner
            assert owner._attempt is owner._proof is owner._state_snapshot is None
            with pytest.raises(NoticeSnapshotNotReady):
                s.pool.state_snapshot(NATIVES[0])
            with pytest.raises(NoticeSnapshotNotReady):
                s.pool.snapshot(NATIVES[0])
            s.notifier.assert_not_awaited()
            s.fallback.assert_not_awaited()
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("rejected", range(3))
def test_state_partial_ack_is_failure_without_clean_or_inventory_revocation(
    tmp_path, rejected
):
    async def run():
        s = await setup(tmp_path)
        try:
            inventory = s.window.begin_inventory()
            s.state.meta_reject[NATIVES[0]] = rejected
            with pytest.raises(OpenCodeProjectionUnavailable):
                await s.pool.submit_state(NATIVES[0])
            assert s.window.is_current(inventory)
            assert s.window.ticket_count == s.window.clean_proof_count == 0
            assert s.window.dirty_sessions == (NATIVES[0],)
            assert len(s.strict_sent) == 1 and len(s.reads) == 5
            assert not s.notice_sent
        finally:
            await close(s)

    asyncio.run(run())


STATE_AWAITS = (
    ("read", NATIVES[0], "detail"),
    ("read", "*", "active"),
    ("read", NATIVES[0], "inbox"),
    ("read", NATIVES[0], "permission"),
    ("read", NATIVES[0], "form"),
    ("strict", NATIVES[0], "meta"),
)


@pytest.mark.parametrize("target", STATE_AWAITS)
@pytest.mark.parametrize("action", ["event", "cancel", "scope", "source"])
def test_state_each_rest_and_strict_await_keeps_original_scope(
    tmp_path, target, action
):
    async def run():
        s = await setup(tmp_path)

        async def hook(event):
            if event != target:
                return
            if action == "event":
                change(s.window)
            elif action == "cancel":
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            elif action == "scope":
                s.client._endpoint = replace(s.client.endpoint)
            else:
                s.identity.fence()

        try:
            s.state.hook = hook
            task = s.pool.submit_state(NATIVES[0])
            expected = (
                asyncio.CancelledError,
                OpenCodeCalibrationChanged,
                SourceIdentityError,
            )
            with pytest.raises(expected):
                await task
            count = len(s.events)
            await asyncio.sleep(0)
            assert len(s.events) == count
            assert s.window.ticket_count == s.window.clean_proof_count == 0
            assert NATIVES[0] in s.window.dirty_sessions
            assert not s.notice_sent
            assert not any(path.endswith("/message") for path in s.reads)
            assert not s.pool._entries[NATIVES[0]].owner._session_lock.locked()
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["full", "state"])
def test_full_and_state_use_one_owned_worker_and_busy_never_waits(tmp_path, kind):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == STATE_AWAITS[0]:
                reached.set()
                await release.wait()

        try:
            s.state.hook = hook
            task = (
                s.pool.submit(NATIVES[0])
                if kind == "full"
                else s.pool.submit_state(NATIVES[0])
            )
            await asyncio.wait_for(reached.wait(), 5)
            before = len(s.events), s.window._serial, s.pool.waiter_count
            assert s.pool.submit_state(NATIVES[0]) is None
            if kind == "full":
                assert s.pool.submit(NATIVES[0]) is task
            else:
                with pytest.raises(OpenCodeCalibrationCapacity):
                    s.pool.submit(NATIVES[0])
                with pytest.raises(OpenCodeCalibrationCapacity):
                    await s.pool.reconcile(NATIVES[0])
            assert before == (len(s.events), s.window._serial, s.pool.waiter_count)
            assert s.pool.owner_count == s.pool.worker_count == 1
            release.set()
            result = await task
            if kind == "state":
                assert result is None
                await spin_until(lambda: s.pool.worker_count == 0)
                result, original = await s.pool.submit(NATIVES[0])
                assert result.ready and original is not None
            else:
                assert result[0].ready
        finally:
            await close(s, releases=(release,))

    asyncio.run(run())


def test_full_submit_and_reconcile_share_original_result_shape_and_shield(tmp_path):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()
        callers = []

        async def hook(event):
            if event == STATE_AWAITS[0]:
                reached.set()
                await release.wait()

        try:
            s.state.hook = hook
            task = s.pool.submit(NATIVES[0])
            await asyncio.wait_for(reached.wait(), 5)
            callers.append(asyncio.create_task(s.pool.reconcile(NATIVES[0])))
            await spin_until(lambda: s.pool.waiter_count == 1)
            callers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await callers[0]
            assert not task.done() and not task.cancelling()
            release.set()
            result, attempt = await task
            assert result.ready
            assert attempt is s.pool._entries[NATIVES[0]].owner._attempt
            assert len(s.reads) == 9
        finally:
            await close(s, tasks=callers, releases=(release,))

    asyncio.run(run())


def test_full_state_cache_detached_guarded_and_does_not_start_work(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            with pytest.raises(NoticeSnapshotNotReady):
                s.pool.state_snapshot(NATIVES[0])
            assert s.pool.owner_count == 0
            result = await s.pool.reconcile(NATIVES[0])
            assert result.ready
            owner = s.pool._entries[NATIVES[0]].owner
            value = s.pool.state_snapshot(NATIVES[0])
            assert isinstance(value, SessionState)
            assert value.session_id == result.session_id
            assert value.external_session_id == NATIVES[0]
            assert value.runtime == "opencode" and value.runtime_id == "rti_pool"
            assert 0 < len(owner._state_snapshot) <= MAX_CACHED_STATE_BYTES == 32768
            assert value.error
            value.error["message"] = "changed"
            value.metadata["nested"] = {"changed": True}
            value.selections["model"] = "changed"
            again = s.pool.state_snapshot(NATIVES[0])
            assert "nested" not in again.metadata
            assert again.selections.get("model") != "changed"
            assert again.error["message"] != "changed"
            before = s.window._serial, len(s.events), s.kv.path.read_bytes()
            assert s.pool.submit_state(NATIVES[0]) is None
            assert before == (s.window._serial, len(s.events), s.kv.path.read_bytes())
            change(s.window)
            with pytest.raises(OpenCodeCalibrationChanged):
                s.pool.state_snapshot(NATIVES[0])
            assert owner._state_snapshot is None
            with pytest.raises(NoticeSnapshotNotReady):
                s.pool.snapshot(NATIVES[0])
            task = s.pool.submit_state(NATIVES[0])
            assert await task is None
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("overflow", [0, 1])
def test_full_state_budget_is_exact_utf8_envelope_without_truncation(
    tmp_path, monkeypatch, overflow
):
    async def run():
        s = await setup(tmp_path)
        try:
            owner = s.pool._owner(NATIVES[0]).owner
            real_read = owner._meta.reconcile

            async def padded(*args, **kwargs):
                result = await real_read(*args, **kwargs)
                state = replace(
                    result.state, metadata={**result.state.metadata, "pad": ""}
                )
                empty = json.dumps(
                    asdict(state),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
                budget = MAX_CACHED_STATE_BYTES - len(empty) + overflow
                assert budget > 0
                state.metadata["pad"] = "汉" * (budget // 3) + "x" * (budget % 3)
                return replace(result, state=state)

            monkeypatch.setattr(owner._meta, "reconcile", padded)
            result = await s.pool.reconcile(NATIVES[0])
            if overflow:
                assert not result.ready and result.reason == "state_snapshot_capacity"
                assert owner._state_snapshot is owner._snapshot is owner._proof is None
                assert NATIVES[0] in s.window.dirty_sessions
                with pytest.raises(NoticeSnapshotNotReady):
                    s.pool.state_snapshot(NATIVES[0])
            else:
                assert (
                    result.ready
                    and len(owner._state_snapshot) == MAX_CACHED_STATE_BYTES
                )
                assert s.pool.state_snapshot(NATIVES[0]).metadata["pad"]
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("action", ["release", "invalidate", "reset", "close"])
def test_full_state_cache_is_cleared_with_owner_lifecycle(tmp_path, action):
    async def run():
        s = await setup(tmp_path)
        try:
            assert (await s.pool.reconcile(NATIVES[0])).ready
            owner = s.pool._entries[NATIVES[0]].owner
            if action == "release":
                owner.release_cache()
            elif action == "invalidate":
                owner.invalidate()
            else:
                await getattr(s.pool, action)()
            assert owner._state_snapshot is owner._snapshot is None
            with pytest.raises(NoticeSnapshotNotReady):
                owner.state_snapshot()
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["submit", "submit_state", "state_snapshot"])
def test_new_pool_entrypoints_check_scope_before_admission(tmp_path, operation):
    async def run():
        s = await setup(tmp_path)
        try:
            s.client._endpoint = replace(s.client.endpoint)
            before = len(s.events), s.window._serial, s.kv.path.read_bytes()
            with pytest.raises(OpenCodeCalibrationChanged):
                getattr(s.pool, operation)(NATIVES[0])
            assert s.pool.owner_count == s.pool.worker_count == 0
            assert before == (len(s.events), s.window._serial, s.kv.path.read_bytes())
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["submit", "submit_state", "state_snapshot"])
def test_new_pool_entrypoints_reject_foreign_loop_without_mutation(tmp_path, operation):
    async def run():
        s = await setup(tmp_path)
        try:
            before = len(s.events), s.window._serial, s.kv.path.read_bytes()

            def foreign():
                async def call():
                    with pytest.raises(ValueError, match="runtime loop"):
                        getattr(s.pool, operation)(NATIVES[0])

                asyncio.run(call())

            await asyncio.to_thread(foreign)
            assert s.pool.owner_count == s.pool.worker_count == 0
            assert before == (len(s.events), s.window._serial, s.kv.path.read_bytes())
        finally:
            await close(s)

    asyncio.run(run())


def test_state_workers_share_four_slot_capacity_without_wrappers(tmp_path):
    async def run():
        s = await setup(tmp_path)
        release = asyncio.Event()

        async def hook(event):
            if event[0] == "read" and event[-1] == "detail":
                await release.wait()

        try:
            s.state.hook = hook
            tasks = [s.pool.submit_state(native) for native in NATIVES[:4]]
            await spin_until(lambda: len(s.events) == 4)
            assert s.pool.owner_count == s.pool.worker_count == 4
            assert s.pool.waiter_count == 0
            assert len(set(tasks)) == 4
            before = len(s.events), s.window._serial
            for method in (s.pool.submit, s.pool.submit_state):
                with pytest.raises(OpenCodeCalibrationCapacity):
                    method(NATIVES[4])
            assert before == (len(s.events), s.window._serial)
            release.set()
            assert await asyncio.gather(*tasks) == [None] * 4
        finally:
            await close(s, releases=(release,))

    asyncio.run(run())


def test_state_cancelled_cleanup_keeps_slot_until_done_and_cancelled_once(tmp_path):
    async def run():
        s = await setup(tmp_path, limits=CalibrationPoolLimits(max_owners=1))
        reached, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        controls = []

        async def hook(event):
            if event == STATE_AWAITS[0]:
                reached.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await release.wait()
                    raise

        try:
            s.state.hook = hook
            task = s.pool.submit_state(NATIVES[0])
            await asyncio.wait_for(reached.wait(), 5)
            s.pool.revoke(NATIVES[0])
            await asyncio.wait_for(cancelling.wait(), 5)
            assert task.cancelling() == 1 and not task.done()
            with pytest.raises(OpenCodeCalibrationCapacity):
                s.pool.submit_state(NATIVES[1])
            s.pool.revoke(NATIVES[0])
            controls.append(asyncio.create_task(s.pool.reset()))
            await asyncio.sleep(0)
            controls.append(asyncio.create_task(s.pool.close()))
            await asyncio.sleep(0)
            assert task.cancelling() == 1 and not task.done()
            assert s.pool.owner_count == s.pool.worker_count == 1
            release.set()
            await asyncio.gather(*controls)
            with pytest.raises(asyncio.CancelledError):
                await task
            assert s.pool.owner_count == s.pool.worker_count == 0
            assert s.window.ticket_count == s.window.clean_proof_count == 0
        finally:
            await close(s, tasks=controls, releases=(release,))

    asyncio.run(run())


def test_state_old_finally_cannot_release_replacement_ticket(tmp_path):
    async def run():
        s = await setup(tmp_path)
        replacement = None

        async def hook(event):
            nonlocal replacement
            if event == STATE_AWAITS[0]:
                replacement = s.window.begin_session(NATIVES[0])

        try:
            s.state.hook = hook
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.pool.submit_state(NATIVES[0])
            assert replacement is not None and s.window.is_current(replacement)
            assert s.window.ticket_count == 1
        finally:
            await close(s)

    asyncio.run(run())


def test_state_does_not_claim_new_source_or_pool_generation_after_return(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path)
        try:
            owner = s.pool._owner(NATIVES[0]).owner
            publish = owner.publish_state

            async def replace_generation():
                await publish()
                s.pool._generation += 1

            monkeypatch.setattr(owner, "publish_state", replace_generation)
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.pool.submit_state(NATIVES[0])
            assert owner._state_snapshot is owner._proof is owner._attempt is None
        finally:
            await close(s)

    asyncio.run(run())


def test_state_unexpected_error_is_sanitized_and_releases_original_ticket(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path)
        try:
            owner = s.pool._owner(NATIVES[0]).owner
            monkeypatch.setattr(
                owner._meta,
                "reconcile",
                AsyncMock(side_effect=RuntimeError("private /path")),
            )
            inventory = s.window.begin_inventory()
            with pytest.raises(OpenCodeProjectionUnavailable) as error:
                await s.pool.submit_state(NATIVES[0])
            assert "private" not in str(error.value)
            assert s.window.is_current(inventory)
            assert s.window.ticket_count == s.window.clean_proof_count == 0
            assert owner._attempt is None
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("lock_name", ["session", "publication", "anchor"])
@pytest.mark.parametrize("action", ["cancel", "invalidate"])
def test_state_waiting_for_each_owned_lock_cannot_claim_ready(
    tmp_path, lock_name, action
):
    async def run():
        s = await setup(tmp_path)
        owner = s.pool._owner(NATIVES[0]).owner
        lock = {
            "session": owner._session_lock,
            "publication": s.publication_lock,
            "anchor": s.identity._lock,
        }[lock_name]
        await lock.acquire()
        task = s.pool.submit_state(NATIVES[0])
        try:
            if lock_name == "session":
                await spin_until(lambda: bool(lock._waiters))
            elif lock_name == "publication":
                await spin_until(lambda: len(s.reads) == 5)
            else:
                await spin_until(lambda: ("strict", NATIVES[0], "meta") in s.events)
            assert not task.done()
            if action == "cancel":
                task.cancel()
                expected = asyncio.CancelledError
            else:
                owner.invalidate()
                expected = OpenCodeCalibrationChanged
            lock.release()
            with pytest.raises(expected):
                await task
            assert owner._attempt is owner._proof is owner._state_snapshot is None
            assert s.window.ticket_count == s.window.clean_proof_count == 0
            assert not any(path.endswith("/message") for path in s.reads)
            if lock_name == "session":
                assert not s.reads and not s.strict_sent
        finally:
            if lock.locked():
                lock.release()
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    ["ticket", "legacy_aba", "reset", "layout", "copied_proof", "source", "endpoint"],
)
def test_full_state_snapshot_needs_original_proof_layout_and_source(tmp_path, kind):
    async def run():
        s = await setup(tmp_path)
        try:
            assert (await s.pool.reconcile(NATIVES[0])).ready
            owner = s.pool._entries[NATIVES[0]].owner
            if kind == "ticket":
                s.window.begin_session(NATIVES[0])
            elif kind == "legacy_aba":
                change(s.window)
                assert s.window.mark_session_reconciled(
                    s.window.begin_session(NATIVES[0])
                )
                assert NATIVES[0] not in s.window.dirty_sessions
            elif kind == "reset":
                s.window.require_runtime_reconcile()
            elif kind == "layout":
                layout(s.index, s.source, ["msg_one", "msg_two"], native=NATIVES[0])
            elif kind == "copied_proof":
                owner._proof = replace(owner._proof)
            elif kind == "source":
                s.identity.fence()
            else:
                s.client._endpoint = replace(s.client.endpoint)
            before = len(s.events)
            with pytest.raises(
                (OpenCodeCalibrationChanged, SourceIdentityError, OpenCodeIndexError)
            ):
                owner.state_snapshot()
            assert len(s.events) == before
            assert owner._state_snapshot is owner._snapshot is None
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["submit", "submit_state", "state_snapshot"])
@pytest.mark.parametrize("native", [None, "not-a-native-id", "ses/path", "../ses", 1])
def test_new_entrypoints_reject_invalid_native_before_owning_work(
    tmp_path, operation, native
):
    async def run():
        s = await setup(tmp_path)
        try:
            before = len(s.events), s.window._serial, s.kv.path.read_bytes()
            with pytest.raises(RuntimeInvalidRequestError):
                getattr(s.pool, operation)(native)
            assert before == (len(s.events), s.window._serial, s.kv.path.read_bytes())
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
        finally:
            await close(s)

    asyncio.run(run())


def test_direct_state_publish_releases_old_cache_without_revoking_inventory(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            assert (await s.pool.reconcile(NATIVES[0])).ready
            owner = s.pool._entries[NATIVES[0]].owner
            inventory = s.window.begin_inventory()
            assert await owner.publish_state() is None
            assert s.window.is_current(inventory)
            assert owner._attempt is owner._proof is owner._state_snapshot is None
            assert s.window.ticket_count == s.window.clean_proof_count == 0
            assert NATIVES[0] in s.window.dirty_sessions
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["full", "state"])
def test_eager_factory_reentrant_native_callback_keeps_original_owned_worker(
    tmp_path, kind
):
    async def run():
        s = await setup(tmp_path)
        loop = asyncio.get_running_loop()
        factory = loop.get_task_factory()
        entered = []
        original = None

        async def hook(event):
            if event != STATE_AWAITS[0] or entered:
                return
            entered.append(asyncio.current_task())
            assert s.pool._entries[NATIVES[0]].task is original is entered[0]
            assert s.pool._entries[NATIVES[0]].kind == kind
            assert s.pool.submit_state(NATIVES[0]) is None
            if kind == "full":
                assert s.pool.submit(NATIVES[0]) is original
            else:
                with pytest.raises(OpenCodeCalibrationCapacity):
                    s.pool.submit(NATIVES[0])
            assert s.pool.owner_count == s.pool.worker_count == 1

        try:
            s.state.hook = hook
            loop.set_task_factory(asyncio.eager_task_factory)
            original = (
                s.pool.submit(NATIVES[0])
                if kind == "full"
                else s.pool.submit_state(NATIVES[0])
            )
            assert not entered and not s.events
            assert s.pool._entries[NATIVES[0]].task is original
            result = await original
            assert entered == [original]
            if kind == "full":
                assert result[0].ready
                assert result[1] is s.pool._entries[NATIVES[0]].owner._attempt
            else:
                assert result is None
            await spin_until(lambda: s.pool.worker_count == 0)
            assert s.counts[f"/api/session/{NATIVES[0]}"] == 1
            assert s.pool.owner_count == 1
        finally:
            loop.set_task_factory(factory)
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["full", "state"])
@pytest.mark.parametrize("control", ["reset", "close"])
def test_eager_reentrant_worker_stays_owned_until_cancel_cleanup_drains(
    tmp_path, kind, control
):
    async def run():
        s = await setup(tmp_path, limits=CalibrationPoolLimits(max_owners=1))
        loop = asyncio.get_running_loop()
        factory = loop.get_task_factory()
        reached, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        controls, owned = [], []

        async def hook(event):
            if event != STATE_AWAITS[0]:
                return
            owned.append(asyncio.current_task())
            assert s.pool.submit_state(NATIVES[0]) is None
            reached.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
                raise

        try:
            s.state.hook = hook
            loop.set_task_factory(asyncio.eager_task_factory)
            original = (
                s.pool.submit(NATIVES[0])
                if kind == "full"
                else s.pool.submit_state(NATIVES[0])
            )
            await asyncio.wait_for(reached.wait(), 5)
            assert owned == [original]
            assert s.pool._entries[NATIVES[0]].task is original
            controls.append(asyncio.create_task(getattr(s.pool, control)()))
            await asyncio.wait_for(cancelling.wait(), 5)
            cleanup = s.pool._cleanup_task
            assert cleanup is not None and not cleanup.done()
            assert original.cancelling() == 1 and not original.done()
            assert s.pool.owner_count == s.pool.worker_count == 1
            controls[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await controls[0]
            assert s.pool._cleanup_task is cleanup and not cleanup.done()
            assert original.cancelling() == 1
            release.set()
            await cleanup
            with pytest.raises(asyncio.CancelledError):
                await original
            assert s.pool._cleanup_task is None
            assert s.pool.owner_count == s.pool.worker_count == s.pool.waiter_count == 0
            assert s.window.ticket_count == s.window.clean_proof_count == 0
            assert s.client._closed is False
        finally:
            loop.set_task_factory(factory)
            await close(s, tasks=controls, releases=(release,))

    asyncio.run(run())
