from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_opencode_identity import TARGET
from test_opencode_live_subscription import CONNECTED, event, frame
from test_opencode_read_sync import close, connect, idle, setup, until

from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged


def test_native_disconnect_checks_anchors_before_reopening_stream(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            await idle(s)
            before = len(s.reads)
            s.streams[0].queue.put_nowait(None)
            await until(lambda: len(s.streams) == 2)
            assert s.reads[before : before + 2] == ["/api/info", "/api/session/ses_0"]
            assert not s.sync._handshake
            s.streams[1].queue.put_nowait(frame(CONNECTED))
            await idle(s)
            assert not s.sync._terminal
        finally:
            await close(s)

    asyncio.run(run())


def test_four_busy_workers_watch_budget_and_cancelled_close_remain_owned(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        cancelling = asyncio.Event()

        async def hook(value):
            if value[0] == "read" and value[1].startswith("/api/session/ses_"):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await s.release.wait()
                    raise

        try:
            await connect(s)
            await idle(s)
            s.hook = hook
            s.sync._state_pending["ses_0"] = s.sync._version
            for i in range(40):
                s.sync.request(f"ses_request_{i}")
            await until(lambda: s.sync._pool.worker_count == 4)
            assert len(s.sync._watched) == len(s.sync._full_pending) == 32
            assert len(s.sync._inflight) == 4
            closing = asyncio.create_task(s.sync.close())
            await until(cancelling.is_set)
            cleanup = s.sync._cleanup_task
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert cleanup is not None and not cleanup.done()
            assert s.sync._pool.worker_count == 4
            again = asyncio.create_task(s.sync.close())
            await asyncio.sleep(0)
            assert s.sync._cleanup_task is cleanup and not again.done()
            s.release.set()
            await again
            assert s.sync._pool.worker_count == 0
        finally:
            await close(s)

    asyncio.run(run())


def test_reset_arriving_during_old_drain_is_processed_before_admission(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path, count=0)
        entered, release = asyncio.Event(), asyncio.Event()
        resets = 0
        original = s.sync._pool.reset

        async def reset():
            nonlocal resets
            resets += 1
            if resets == 1:
                entered.set()
                await release.wait()
            await original()

        monkeypatch.setattr(s.sync._pool, "reset", reset)
        try:
            await connect(s)
            await until(entered.is_set)
            s.sync.request()
            s.sync.request("ses_requested")
            assert not any(path.endswith("ses_requested") for path in s.reads)
            release.set()
            await idle(s)
            assert resets >= 2
            assert s.sync.state("ses_requested") is not None
        finally:
            release.set()
            await close(s)

    asyncio.run(run())


def test_old_quarantine_does_not_fence_a_replacement_source(tmp_path):
    async def run():
        s = await setup(tmp_path, count=0)
        try:
            s.identity.fence()
            replacement = await s.identity.calibrate(
                TARGET, AsyncMock(return_value=None)
            )
            s.sync._quarantine()
            s.identity.assert_current(replacement)
            assert s.sync._terminal
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["global", "overflow"])
def test_global_epoch_change_requeues_all_watched_without_unbounded_hints(
    tmp_path, kind
):
    async def run():
        s = await setup(tmp_path, count=0)
        try:
            s.sync._window.open()
            s.sync._notify("connected")
            for i in range(32):
                s.sync.request(f"ses_watched_{i}")
            s.sync._full_pending.clear()
            s.sync._revisions = {f"ses_known_{i}": "r" for i in range(1024)}
            for i in range(2048):
                s.sync._notify("changed", f"ses_unknown_{i}")
            assert not s.sync._state_pending
            if kind == "global":
                s.sync._window.append(event("unknown.future"), session_id=None)
                s.sync._notify("changed", None)
            else:
                s.sync._window.require_runtime_reconcile()
                s.sync._notify("changed", "ses_unknown")
            assert len(s.sync._state_pending) == 1024
            assert len(s.sync._full_pending) == 32
            assert s.sync._reset_needed and not s.reads
            for _ in range(10):
                s.sync._notify("changed", None)
            assert len(s.sync._state_pending) == 1024
        finally:
            await close(s)

    asyncio.run(run())


def test_continuous_changes_are_bounded_then_quiescence_converges(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            for _ in range(40):
                s.streams[0].queue.put_nowait(frame(event(hint="ses_0")))
                await asyncio.sleep(0)
                assert s.sync._pool.worker_count <= 4
                assert len(s.sync._state_pending) <= 1024
                assert len(s.sync._full_pending) <= 32
            await idle(s)
            assert s.sync.state("ses_0") is not None
            assert not s.sync._window.buffered_events
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "field",
    [
        "host",
        "client",
        "identity",
        "window",
        "index",
        "pool",
        "inventory",
        "subscriber",
    ],
)
def test_replacement_dependency_is_rejected_before_rpc_mapping_io(tmp_path, field):
    async def run():
        s = await setup(tmp_path, count=0)
        attribute = "_" + field
        original = getattr(s.sync, attribute)
        try:
            setattr(s.sync, attribute, object())
            with pytest.raises(OpenCodeCalibrationChanged):
                s.sync.resolve("wrong", "ses_one")
            assert not s.reads
        finally:
            setattr(s.sync, attribute, original)
            await close(s)

    asyncio.run(run())


def test_foreign_loop_control_rejects_before_mutation(tmp_path):
    async def run():
        s = await setup(tmp_path, count=0)

        async def foreign():
            before = s.sync._version, s.sync._closed, s.sync._window.epoch
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.sync.close()
            for operation in (s.sync.start, s.sync.request):
                with pytest.raises(OpenCodeCalibrationChanged):
                    operation()
            assert before == (s.sync._version, s.sync._closed, s.sync._window.epoch)

        try:
            await asyncio.to_thread(lambda: asyncio.run(foreign()))
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("field", ["window", "pool", "inventory"])
@pytest.mark.parametrize("operation", ["close", "quarantine"])
def test_cleanup_owns_original_dependencies_not_foreign_replacements(
    tmp_path, field, operation
):
    async def run():
        s = await setup(tmp_path / "original", count=0)
        other = await setup(tmp_path / "foreign", count=0)
        original = getattr(s.sync, "_" + field)
        foreign = getattr(other.sync, "_" + field)
        other.sync._window.open()
        foreign_ticket = other.sync._window.begin_inventory()
        foreign_epoch = other.sync._window.epoch
        try:
            setattr(s.sync, "_" + field, foreign)
            if operation == "close":
                await s.sync.close()
            else:
                s.sync._quarantine()
                await s.sync.close()
            assert s.sync._originals[6]._closed
            assert not other.sync._pool._closed
            assert other.sync._window.epoch == foreign_epoch
            assert other.sync._window.is_current(foreign_ticket)
            other.identity.assert_current(other.source)
        finally:
            setattr(s.sync, "_" + field, original)
            await close(s)
            await close(other)

    asyncio.run(run())


def test_runtime_cancelled_stop_does_not_close_client_before_workers_drain(tmp_path):
    async def run():
        s = await setup(tmp_path, count=0, runtime=True)
        cancelling = asyncio.Event()

        async def hook(value):
            if value == ("read", "/api/session/ses_owned"):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await s.release.wait()
                    raise

        try:
            await connect(s)
            await idle(s)
            s.hook = hook
            s.sync.request("ses_owned")
            await until(lambda: s.sync._pool.worker_count == 1)
            stopping = asyncio.create_task(s.runtime.stop())
            await until(cancelling.is_set)
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopping
            cleanup = s.runtime._close_task
            assert cleanup is not None and not cleanup.done()
            assert not s.client._closed
            s.release.set()
            await s.runtime.stop()
            assert s.client._closed and s.runtime._sync is None
        finally:
            await close(s)

    asyncio.run(run())


def test_permanent_full_failure_cannot_revoke_every_slow_inventory(tmp_path):
    async def run():
        s = await setup(tmp_path, count=12)
        s.status["ses_broken"] = 500

        async def hook(value):
            if value == ("strict", "session.meta.upsert"):
                await asyncio.sleep(0.001)

        try:
            s.hook = hook
            s.sync.request("ses_broken")
            await connect(s)
            await until(
                lambda: not s.sync._inventory_needed and s.sync._scan_task is None
            )
            await until(lambda: s.counts["/api/session/ses_broken"] > 0)
            assert len(s.sync._known) == 12
            assert (
                sum(batch[0]["method"] == "session.inventory.begin" for batch in s.sent)
                == 1
            )
            assert (
                sum(
                    batch[0]["method"] == "session.inventory.complete"
                    for batch in s.sent
                )
                == 1
            )
            assert "ses_broken" in s.sync._full_pending
        finally:
            await close(s)

    asyncio.run(run())
