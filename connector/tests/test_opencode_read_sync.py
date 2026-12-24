from __future__ import annotations

import asyncio
import copy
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
from test_opencode_identity import TARGET, admitted
from test_opencode_live_subscription import CONNECTED, ControlledStream, event, frame
from test_opencode_provider import ENDPOINT, confirm_runtime

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.errors import (
    RuntimeConflictError,
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
)
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtimes.opencode.calibration_pool import OpenCodeCalibrationCapacity
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.read_sync import ReadOnlySync
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.server.runtime_host import ConnectorRuntimeHost


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.001)


def native(native_id):
    row = fixture("session.failed")["response"]["json"]["data"]
    row["id"] = native_id
    return row


async def setup(tmp_path, *, count=2, runtime=False, replay=None, environment=None):
    s = SimpleNamespace(
        natives=[f"ses_{i}" for i in range(count)],
        streams=[],
        reads=[],
        sent=[],
        counts=Counter(),
        hook=None,
        reject=None,
        pid=TARGET.connection_generation[1],
        version="2.2.5",
        status={},
        release=asyncio.Event(),
        messages=None,
    )
    kv = JsonKeyValueStore(tmp_path / "sync-kv.json")
    s.kv = kv

    async def mark(value):
        if s.hook:
            await s.hook(value)

    async def handle(request):
        assert request.method == "GET" and not await request.aread()
        path = request.url.path
        s.reads.append(path)
        s.counts[path] += 1
        await mark(("read", path))
        if path == "/api/info":
            return httpx.Response(200, json={"version": s.version, "pid": s.pid})
        if path == "/api/event":
            stream = ControlledStream()
            s.streams.append(stream)
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=stream
            )
        if replay is not None:
            response = replay(request)
            if response is not None:
                return response
        if path == "/api/session":
            return httpx.Response(
                200,
                json={"data": [native(n) for n in s.natives], "cursor": {"next": None}},
            )
        if path == "/api/session/active":
            return httpx.Response(200, json={"data": {}})
        pieces = path.removeprefix("/api/session/").split("/")
        n = pieces[0]
        kind = pieces[1] if len(pieces) > 1 else "detail"
        if s.status.get(n):
            return httpx.Response(s.status[n], json={})
        if kind == "detail":
            return httpx.Response(200, json={"data": native(n)})
        if kind == "message":
            return httpx.Response(
                200,
                json=page(
                    *(
                        s.messages
                        if s.messages is not None
                        else [message(), message("msg_two")]
                    )
                ),
            )
        assert kind in {"permission", "form", "inbox"}
        return httpx.Response(200, json={"data": []})

    async def strict(items):
        s.sent.append(copy.deepcopy(items))
        await mark(("strict", items[0]["method"]))
        if s.reject is not None:
            raise s.reject
        return {"accepted": len(items), "rejected": []}

    async def deliver(items):
        await mark(("notice", items[0]["operation"]))
        return receipt(items)["results"]

    s.base = ConnectorRuntimeHost(
        "conn_sync",
        AsyncMock(),
        AsyncMock(),
        strict_ingest_notifications=strict,
        notice_delivery=deliver,
    )
    s.base._runtime_kv = kv
    s.host = RuntimeInstanceHost(
        s.base, RuntimeInstanceSpec("rti_sync", "opencode", "Sync")
    )
    if runtime:
        # Provider test helper rebinds config to rti_opencode.
        s.host = replace(
            s.host, instance=RuntimeInstanceSpec("rti_opencode", "opencode", "Sync")
        )
        s.runtime, _, s.clients = await confirm_runtime(
            tmp_path, handle, values=ENDPOINT, host=s.host, environment=environment
        )
        await s.runtime.start()
        s.sync = s.runtime._sync
        s.client = s.runtime._client
        s.identity, s.source = s.runtime._identity_store, s.runtime._verified
    else:
        s.identity, s.source, _ = await admitted(kv)
        s.client = OpenCodeClient(
            OpenCodeEndpoint(TARGET.connection_generation[2]),
            transport=httpx.MockTransport(handle),
        )
        s.sync = ReadOnlySync(
            client=s.client,
            host=s.host,
            identity=s.identity,
            source=s.source,
            runtime_id="rti_sync",
        )
    # Keep fault tests fast; these are private test-only lower retry settings.
    s.sync._retry_min, s.sync._retry_max = 0.002, 0.02
    return s


async def connect(s):
    s.sync.start()
    await until(lambda: s.streams)
    s.streams[-1].queue.put_nowait(frame(CONNECTED))
    await until(lambda: s.sync._handshake)


async def idle(s):
    await until(
        lambda: (
            not s.sync._inventory_needed
            and not s.sync._scan_task
            and not s.sync._inflight
            and not s.sync._state_pending
            and not s.sync._full_pending
        )
    )


async def close(s):
    s.release.set()
    if hasattr(s, "runtime"):
        await s.runtime.stop()
    else:
        await s.sync.close()
        assert not s.client._closed  # borrowed by sync, owned by runtime
        await s.client.aclose()
    assert all(t.done() for t in s.sync._tasks)
    assert s.sync._pool.worker_count == 0 and not s.client._responses
    assert s.sync._pool.owner_count == 0


def test_oversized_tool_is_not_replayed_until_next_calibration(tmp_path):
    async def run():
        s = await setup(tmp_path)
        item = message(text="x" * (160 * 1024))
        s.messages = [item]
        try:
            await connect(s)
            await idle(s)
            state = await s.sync.rpc_state("ses_0")
            assert (
                state is not None and state.metadata["historyGap"] == "history_partial"
            )
            await idle(s)
            assert s.sync.snapshot("ses_0")["notices"] == []
            assert s.sync._window.clean_proof_count == 0
            assert "ses_0" in s.sync._window.dirty_sessions
            await asyncio.sleep(0.12)
            assert s.counts["/api/session/ses_0/message"] == 2
            s.messages = [message()]
            s.streams[-1].queue.put_nowait(
                frame(event("session.step.ended", hint="ses_0"))
            )
            await until(lambda: s.counts["/api/session/ses_0/message"] >= 4)
            await idle(s)
            assert s.sync._window.clean_proof_count == 1
            assert "historyGap" not in s.sync.state("ses_0").metadata
        finally:
            await close(s)

    asyncio.run(run())


def test_native_completion_reuses_unchanged_history_and_leaves_other_session_alone(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path)
        try:
            await connect(s)
            await idle(s)
            for name in s.natives:
                assert await s.sync.rpc_state(name) is not None
            await idle(s)
            before = s.counts.copy()
            s.sent.clear()
            s.messages = [message(), message("msg_two"), message("msg_three")]
            for kind in (
                "session.step.streamed",
                "session.step.ended",
                "session.usage.updated",
                "session.execution.succeeded",
            ):
                s.streams[-1].queue.put_nowait(frame(event(kind, hint="ses_0")))
            path = "/api/session/ses_0/message"
            await until(lambda: s.counts[path] >= before[path] + 2)
            await idle(s)
            assert s.counts["/api/session"] == before["/api/session"]
            assert s.counts["/api/session/ses_1"] == before["/api/session/ses_1"]
            other = "/api/session/ses_1/message"
            assert s.counts[other] == before[other]
            assert s.sync.state("ses_0") is not None
            assert s.sync.state("ses_1") is not None
            assert (
                sum(
                    row["method"] == "timeline.sync"
                    for batch in s.sent
                    for row in batch
                )
                == 1
            )

            s.sent.clear()
            s.sync.request("ses_0", resend=True)
            await idle(s)
            assert (
                sum(
                    row["method"] == "timeline.sync"
                    for batch in s.sent
                    for row in batch
                )
                == 3
            )
        finally:
            await close(s)

    asyncio.run(run())


def test_known_session_events_only_republish_affected_state(tmp_path):
    async def run():
        s = await setup(tmp_path, count=7)
        try:
            await connect(s)
            await idle(s)
            before = s.counts.copy()
            s.streams[-1].queue.put_nowait(
                frame(event("session.step.ended", hint="ses_5"))
            )
            await until(
                lambda: s.counts["/api/session/ses_5"] > before["/api/session/ses_5"]
            )
            await idle(s)
            assert s.counts["/api/session"] == before["/api/session"]
            assert s.counts["/api/session/ses_0"] == before["/api/session/ses_0"]
            s.natives.append("ses_new")
            s.streams[-1].queue.put_nowait(
                frame(event("session.execution.started", hint="ses_new"))
            )
            await until(lambda: len(s.sync._known) == 8)
            await idle(s)
            assert s.counts["/api/session"] > before["/api/session"]
        finally:
            await close(s)

    asyncio.run(run())


def test_handshake_gates_inventory_and_background_state_never_reads_history(tmp_path):
    async def run():
        s = await setup(tmp_path, count=12)
        try:
            s.sync.start()
            await until(lambda: s.streams)
            assert not s.sent and s.reads == ["/api/event"]
            s.streams[0].queue.put_nowait(frame(CONNECTED))
            await idle(s)
            assert len(s.sync._known) == len(s.sync._revisions) == 12
            assert not any(p.endswith("/message") for p in s.reads)
            assert (
                len(
                    [
                        i
                        for batch in s.sent
                        for i in batch
                        if i["method"] == "session.state.updated"
                    ]
                )
                == 12
            )
            assert s.sync._window.runtime_dirty and s.sync._window.dirty_sessions
            assert s.sync._window.clean_proof_count == 0
        finally:
            await close(s)

    asyncio.run(run())


def test_periodic_compensation_recovers_without_events_or_user_navigation(tmp_path):
    async def run():
        s = await setup(tmp_path, count=3)
        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            await idle(s)
            before = s.counts.copy()
            epoch = s.sync._window.epoch
            # No SSE events or explicit request: the owned timer must wake.
            s.natives.append("ses_new")
            s.sync._compensation_at = s.sync._loop.time() + 0.02
            s.sync._wake.set()  # install the accelerated test deadline
            await until(lambda: len(s.sync._known) == 4)
            await until(
                lambda: (
                    s.counts["/api/session/ses_0/message"]
                    > before["/api/session/ses_0/message"]
                )
            )
            await idle(s)
            assert s.sync._window.epoch == epoch
            assert len(s.streams) == 1  # no reconnect/reset for compensation
            for n in s.natives:
                assert s.counts[f"/api/session/{n}"] > before[f"/api/session/{n}"]
                if n != "ses_0":
                    assert s.counts[f"/api/session/{n}/message"] == 0
        finally:
            await close(s)

    asyncio.run(run())


def test_scoped_events_pass_a_periodic_backlog_but_allow_fifo_progress(tmp_path):
    async def run():
        s = await setup(tmp_path, count=24)
        try:
            await connect(s)
            await idle(s)
            s.reads.clear()
            s.sync._compensate()
            for native_id in s.natives[12:]:
                s.sync._notify("event", native_id)
            await idle(s)
            details = [
                path.removeprefix("/api/session/")
                for path in s.reads
                if path.startswith("/api/session/ses_") and path.count("/") == 3
            ]
            assert details[:7] == s.natives[12:19]
            assert details[7] == "ses_0"
            assert set(details) == set(s.natives)
            assert not s.sync._changed_states
        finally:
            await close(s)

    asyncio.run(run())


def test_interrupted_inventory_cools_only_the_scan_and_keeps_scoped_updates(tmp_path):
    async def run():
        s = await setup(tmp_path, count=3)
        entered = asyncio.Event()

        async def hook(value):
            if value == ("read", "/api/session"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.sync._retry_min = 0.25
            s.hook = hook
            s.sync._dirty_inventory()
            s.sync._wake.set()
            await until(entered.is_set)
            before = s.sync._version
            s.streams[-1].queue.put_nowait(frame(event(hint="ses_2")))
            await until(lambda: s.sync._version > before)
            s.release.set()
            await until(lambda: s.sync._scan_retry_at > 0)
            assert s.sync._retry_at == 0
            await idle(s)
            assert s.counts["/api/session/ses_2"] == 2
            assert s.counts["/api/session"] == 3
            assert not s.sync._changed_states
        finally:
            s.release.set()
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("scan", [False, True])
def test_event_after_worker_returns_before_reap_does_not_block_states(tmp_path, scan):
    async def run():
        s = await setup(tmp_path, count=1)
        sync = s.sync
        try:
            sync._window.open()
            sync._epoch = sync._window.epoch
            sync._revisions = {"ses_0": 1}
            if not scan:
                sync._inventory_needed = False
                sync.request("ses_0")
            sync._schedule()
            task = sync._scan_task if scan else sync._inflight["ses_0"][0]
            await task
            sync._window.append(event(hint="ses_0"), session_id="ses_0")
            sync._notify("event", "ses_0")
            assert sync._reap()
            assert sync._retry_at == 0 and sync._failures == 0
            assert (sync._scan_retry_at > 0) == scan
            assert list(sync._changed_states) == ["ses_0"]
            assert sync._state_pending["ses_0"] == sync._version
            if not scan:
                assert sync._full_pending["ses_0"] == sync._version
        finally:
            await close(s)

    asyncio.run(run())


def test_scoped_event_admission_failure_rotates_both_queues(tmp_path, monkeypatch):
    async def run():
        s = await setup(tmp_path, count=2)
        sync = s.sync
        attempts = []

        def fail(native_id, *, force):
            attempts.append(native_id)
            raise OpenCodeCalibrationCapacity()

        monkeypatch.setattr(sync._pool, "submit_state", fail)
        try:
            sync._window.open()
            sync._epoch = sync._window.epoch
            sync._inventory_needed = False
            sync._revisions = dict.fromkeys(s.natives, 1)
            for n in s.natives:
                sync._notify("event", n)
            for _ in range(2):
                sync._schedule()
            assert attempts == s.natives
            assert list(sync._changed_states) == list(sync._state_pending) == s.natives
            assert sync._failures == 2
        finally:
            await close(s)

    asyncio.run(run())


def test_compensation_coalesces_slow_inflight_history_without_cancelling(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        entered = asyncio.Event()

        async def hook(value):
            if value == ("read", "/api/session/ses_0/message"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.hook = hook
            s.sync.request("ses_0")
            await until(entered.is_set)
            task = s.sync._inflight["ses_0"][0]
            version = s.sync._full_pending["ses_0"]
            for _ in range(3):
                s.sync._compensate()
            s.sync._wake.set()
            await asyncio.sleep(0.03)
            assert s.sync._inflight["ses_0"][0] is task
            assert not task.cancelling()
            assert s.sync._full_pending["ses_0"] == version
            s.release.set()
            await idle(s)
            assert s.counts["/api/session/ses_0/message"] == 2
        finally:
            await close(s)

    asyncio.run(run())


def test_full_demand_produces_detached_authority_and_polling_does_not_restart(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        entered = asyncio.Event()

        async def hook(value):
            if value == ("read", "/api/session/ses_0/message"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.hook = hook
            assert s.sync.state("ses_0") is None
            await until(entered.is_set)
            version = s.sync._full_pending["ses_0"]
            for _ in range(50):
                assert s.sync.state("ses_0") is None
                with pytest.raises(NoticeSnapshotNotReady):
                    s.sync.snapshot("ses_0")
            assert s.sync._full_pending["ses_0"] == version
            s.release.set()
            await idle(s)
            value = s.sync.state("ses_0")
            assert value is not None
            value.metadata["synthetic"] = True
            assert "synthetic" not in s.sync.state("ses_0").metadata
            snapshot = s.sync.snapshot("ses_0")
            snapshot["scope"]["sessionId"] = "bad"
            assert s.sync.snapshot("ses_0")["scope"]["sessionId"] != "bad"
            assert (
                s.counts["/api/session/ses_0/message"] == 2
            )  # two-pass history, one full
            assert not s.sync._full_pending
        finally:
            await close(s)

    asyncio.run(run())


def test_open_during_slow_inventory_does_not_wait_for_directory_or_next_tick(tmp_path):
    async def run():
        s = await setup(tmp_path)
        entered = asyncio.Event()

        async def hold_directory(value):
            if value == ("read", "/api/session"):
                entered.set()
                await s.release.wait()

        try:
            s.hook = hold_directory
            await connect(s)
            await until(entered.is_set)
            scan_version = s.sync._inventory_version
            for _ in range(3):
                s.sync._compensate()
            assert s.sync._inventory_version == scan_version
            aa = s.identity.session_id(s.source, "ses_0")
            state = await s.sync.rpc_state(s.sync.resolve(aa, "ses_0"))
            assert state is not None and state.session_id == aa
            assert not s.release.is_set()
            assert s.counts["/api/session/ses_0/message"] == 2
            assert not s.counts["/api/session/ses_1/message"]
            s.release.set()
            await idle(s)
            assert s.counts["/api/session"] == 1
        finally:
            await close(s)

    asyncio.run(run())


def test_takeover_controls_use_live_activity_while_history_is_blocked(tmp_path):
    async def run():
        def replay(request):
            if request.url.params.get("type") == "user":
                return httpx.Response(200, json=page())

        s = await setup(tmp_path, count=1, runtime=True, replay=replay)
        entered = asyncio.Event()

        async def block_history(value):
            if value == ("read", "/api/session/ses_0/message"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            aa = s.identity.session_id(s.source, "ses_0")
            await s.runtime.set_session_takeover(aa, "ses_0", True)
            s.hook = block_history
            await until(entered.is_set)
            async with asyncio.timeout(2):
                caps = await s.runtime.get_session_capabilities(aa, "ses_0")
                state = await s.runtime.get_session_state(aa, "ses_0")
            assert state.status == "error" and state.session_id == aa
            assert any(
                cap.capability_id == "session.send_message"
                and cap.available
                and cap.allowed
                for cap in caps.capabilities
            )
            assert not s.release.is_set()
            with pytest.raises(NoticeSnapshotNotReady):
                await s.runtime.get_session_notice_snapshot(aa, "ses_0")
            await s.runtime.set_session_takeover(aa, "ses_0", False)
            caps = await s.runtime.get_session_capabilities(aa, "ses_0")
            assert not any(cap.available or cap.allowed for cap in caps.capabilities)
            s.release.set()
            await idle(s)
        finally:
            await close(s)

    asyncio.run(run())


def test_notice_rpc_joins_the_original_form_ack_without_waiting_for_history(tmp_path):
    async def run():
        pending = False

        def replay(request):
            if pending and request.url.path == "/api/session/ses_0/form":
                value = fixture("forms.pending")["response"]["json"]
                return httpx.Response(
                    200,
                    json=json.loads(
                        json.dumps(value).replace("ses_fixture_a", "ses_0")
                    ),
                )

        s = await setup(tmp_path, runtime=True, count=1, replay=replay)
        ack_started = asyncio.Event()
        ack_release = asyncio.Event()
        history = asyncio.Event()

        async def hold(value):
            if value[0] == "notice":
                ack_started.set()
                await ack_release.wait()
            if value == ("read", "/api/session/ses_0/message"):
                history.set()
                await s.release.wait()

        reader = None
        try:
            await connect(s)
            await idle(s)
            pending = True
            s.hook = hold
            s.sync.request("ses_0")
            await until(ack_started.is_set)
            aa = s.identity.session_id(s.source, "ses_0")
            reader = asyncio.create_task(
                s.runtime.get_session_notice_snapshot(aa, "ses_0")
            )
            await asyncio.sleep(0)
            assert not reader.done()
            ack_release.set()
            result = await asyncio.wait_for(reader, 2)
            assert result["scope"]["sessionId"] == aa and len(result["notices"]) == 1
            await until(history.is_set)
            assert not s.release.is_set()
            assert s.sync._state_waiters == 0
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync._pool.state_snapshot("ses_0")
        finally:
            ack_release.set()
            if reader is not None:
                await asyncio.gather(reader, return_exceptions=True)
            await close(s)

    asyncio.run(run())


def test_notice_rpc_cancellation_and_timeout_never_clear_pending_notices(tmp_path):
    async def run():
        s = await setup(tmp_path)
        entered = asyncio.Event()

        async def hold(value):
            if value == ("read", "/api/session/ses_0/message"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.hook = hold
            reader = asyncio.create_task(s.sync.rpc_snapshot("ses_0", timeout=5))
            await until(entered.is_set)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
            with pytest.raises(NoticeSnapshotNotReady):
                await s.sync.rpc_snapshot("ses_0", timeout=0.01)
            assert s.sync._state_waiters == 0
            assert not s.sync._inflight["ses_0"][0].cancelling()
            s.release.set()
            await idle(s)
            assert (await s.sync.rpc_snapshot("ses_0"))["notices"] == []
        finally:
            await close(s)

    asyncio.run(run())


def test_recent_messages_visible_before_backfill_and_not_republished(tmp_path):
    async def run():
        messages = [message(f"msg_{i}", text=f"line {i}") for i in range(105)]

        def replay(request):
            if request.url.path != "/api/session/ses_0/message":
                return None
            query = dict(request.url.params)
            if query.get("order") == "desc":
                assert query["limit"] == "20"
                return httpx.Response(
                    200, json=page(*messages[:-21:-1], cursor="older")
                )
            if "cursor" not in query:
                return httpx.Response(200, json=page(*messages[:100], cursor="next"))
            return httpx.Response(200, json=page(*messages[100:]))

        s = await setup(tmp_path, replay=replay)
        entered = asyncio.Event()

        def published():
            return [
                item
                for batch in s.sent
                for notice in batch
                if notice["method"] == "timeline.sync"
                for item in notice["params"]["items"]
                if item["source"]["itemType"] == "text"
            ]

        async def hold(value):
            path = "/api/session/ses_0/message"
            if value == ("read", path) and s.counts[path] == 3:
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.hook = hold
            s.sync.request("ses_0")
            await until(entered.is_set)
            first = published()
            assert len(first) == 20
            assert first[0]["source"]["itemId"] == "msg_104"
            assert first[-1]["source"]["itemId"] == "msg_85"
            assert not s.sync._index._layouts
            s.release.set()
            async with asyncio.timeout(45):
                while s.sync._full_pending:
                    await asyncio.sleep(0.01)
            all_items = published()
            assert (
                len(all_items) == len(messages) == len({it["id"] for it in all_items})
            )
            assert [
                it["source"]["itemId"]
                for it in sorted(all_items, key=lambda it: it["orderSeq"])
            ] == [m["id"] for m in messages]
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "prior, offset, indexed",
    [
        (209, 3, 0),
        (209, 110, 0),
        (209, 341, 0),
        (200, 110, 200),
        (200, 3, 150),
        (50, 109, 0),
        (50, 4, 0),
        (205, 110, 301),
    ],
)
def test_current_user_precedes_old_backfill_and_keeps_original_order(
    tmp_path, prior, offset, indexed
):
    async def run():
        # A single native turn can span many pages of tools. The user must
        # arrive before the old archive even if the latter never finishes.
        count = prior + 1 + offset
        messages = [message(f"msg_{i}") for i in range(count)]
        messages[prior] = {
            "type": "user",
            "time": {"created": 1},
            "id": f"msg_{prior}",
            "text": "latest instruction",
        }
        messages[6] = {**messages[prior], "id": "msg_6", "text": "older input"}
        archive_reads = 0

        def replay(request):
            nonlocal archive_reads
            if request.url.path != "/api/session/ses_0/message":
                return None
            query = dict(request.url.params)
            limit = int(query["limit"])
            order, start = query.get("cursor", query.get("order", "asc") + ":0").split(
                ":"
            )
            start = int(start)
            if order == "asc" and start == 0:
                archive_reads += 1
                if archive_reads > 1:
                    return httpx.Response(503)
            block = (messages if order == "asc" else messages[::-1])[
                start : start + limit
            ]
            cursor = f"{order}:{start + limit}" if start + limit < count else None
            return httpx.Response(200, json=page(*block, cursor=cursor))

        s = await setup(tmp_path, replay=replay)
        if indexed:
            index = s.sync._index
            scan = index.begin_layout(s.source, "ses_0")
            for start in range(0, indexed, 100):
                index.append_layout_page(
                    s.source,
                    scan,
                    [m["id"] for m in messages[start : min(indexed, start + 100)]],
                )
            index.finish_layout(s.source, scan, complete=True)

        def published():
            return [
                item
                for batch in s.sent
                for notice in batch
                if notice["method"] == "timeline.sync"
                for item in notice["params"]["items"]
                if item["source"]["itemType"] in ("text", "message")
                and item["role"] in ("user", "assistant")
            ]

        ready = asyncio.Event()

        async def hold(value):
            if value == ("strict", "timeline.sync") and (
                any(it["role"] == "user" for it in published()) or archive_reads > 1
            ):
                ready.set()
                await s.release.wait()
            if archive_reads > 1:
                ready.set()

        try:
            await connect(s)
            await idle(s)
            s.hook = hold
            s.sync.request("ses_0")
            await asyncio.wait_for(ready.wait(), 15)
            rows = published()
            assert [it["source"]["itemId"] for it in rows if it["role"] == "user"] == [
                f"msg_{prior}"
            ]
            if offset <= 110 and count > 100:
                assert rows[0]["role"] == "user"
                assert not s.sync._index._layouts
            assert all(it["orderSeq"] > rows[-1]["orderSeq"] for it in rows[:-1])
            assert archive_reads == 1
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "indexed, interrupt", [(0, False), (399, False), (399, True), (418, True)]
)
def test_recent_turns_survive_newer_input_before_archive_backfill(
    tmp_path, indexed, interrupt
):
    async def run():
        # A newer input has displaced a long, previously unacknowledged turn.
        # An interrupted import can leave slots without any published parts.
        messages = [message(f"msg_{i}") for i in range(418)]
        for i in (4, 278, 290, 406):
            messages[i] = {
                "type": "user",
                "time": {"created": 1},
                "id": f"msg_{i}",
                "text": f"instruction {i}",
            }
        archived = asyncio.Event()
        starts = 0

        def replay(request):
            nonlocal starts
            if request.url.path != "/api/session/ses_0/message":
                return None
            query = dict(request.url.params)
            order, raw = query.get("cursor", query.get("order", "asc") + ":0").split(
                ":"
            )
            start = int(raw)
            stop = start + int(query["limit"])
            if interrupt and order == "asc" and start == 100:
                archived.set()
                return httpx.Response(503)
            if order == "asc" and start == 0:
                starts += 1
                if starts > 1:
                    archived.set()
                    return httpx.Response(503)
            rows = messages if order == "asc" else messages[::-1]
            cursor = f"{order}:{stop}" if stop < len(rows) else None
            return httpx.Response(200, json=page(*rows[start:stop], cursor=cursor))

        s = await setup(tmp_path, replay=replay)
        try:
            if indexed:
                index = s.sync._index
                scan = index.begin_layout(s.source, "ses_0")
                for start in range(0, indexed, 100):
                    index.append_layout_page(
                        s.source,
                        scan,
                        [m["id"] for m in messages[start : min(indexed, start + 100)]],
                    )
                index.finish_layout(s.source, scan, complete=True)
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            await asyncio.wait_for(archived.wait(), 35)
            rows = [
                item
                for batch in s.sent
                for notice in batch
                if notice["method"] == "timeline.sync"
                for item in notice["params"]["items"]
                if item["role"] in ("user", "assistant")
            ]
            assert rows[0]["source"]["itemId"] == "msg_406"
            ordered = sorted(rows, key=lambda item: item["orderSeq"])
            assert [i["content"]["text"] for i in ordered if i["role"] == "user"] == [
                "instruction 278",
                "instruction 290",
                "instruction 406",
            ]
            if interrupt:
                assert not s.sync._index._layouts
                assert starts == 1
            else:
                assert [i["source"]["itemId"] for i in ordered] == [
                    m["id"] for m in messages[278:]
                ]
            assert len({i["orderSeq"] for i in ordered}) == len(ordered)
            assert not s.sync._window.clean_proof_count
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "during_priority, block_directory", [(False, False), (True, False), (False, True)]
)
def test_backfill_tail_changes_without_an_sse_event(
    tmp_path, monkeypatch, during_priority, block_directory
):
    async def run():
        # A separate native client shares the DB, but the attached service
        # need not emit its event. Detect it while the old read is still busy.
        from connector.runtimes.opencode import history_sync

        monkeypatch.setattr(history_sync, "TAIL_CHECK_INTERVAL", 0)
        messages = [message(f"msg_{i}") for i in range(32)]
        user = {"type": "user", "id": "msg_new", "time": {"created": 2}, "text": "new"}
        if during_priority:
            messages[10] = {**user, "id": "msg_10", "text": "earlier"}
        received = []
        done = asyncio.Event()
        directory = asyncio.Event()
        checks = 0

        def replay(request):
            nonlocal checks
            if request.url.path != "/api/session/ses_0/message":
                return None
            query = dict(request.url.params)
            if query.get("order") == "desc":
                assert query["limit"] == "1"
                checks += 1
                if checks == 1:
                    return httpx.Response(503)  # an optional probe cannot block a read
                return httpx.Response(200, json=page(messages[-1]))
            return httpx.Response(200, json=page(*messages))

        s = await setup(tmp_path, count=1, replay=replay)

        async def mark(value):
            if block_directory and value == ("read", "/api/session"):
                directory.set()
                await s.release.wait()
            if value != ("strict", "timeline.sync"):
                return
            for item in s.sent[-1][0]["params"]["items"]:
                if item["role"] not in ("user", "assistant"):
                    continue
                received.append(item["source"]["itemId"])
                if len(received) == 1:
                    messages.append(user)
                if received[-1] == "msg_new":
                    done.set()
                    await s.release.wait()

        try:
            s.hook = mark
            await connect(s)
            if block_directory:
                await until(directory.is_set)
            else:
                await idle(s)
            s.sync._retry_min = s.sync._retry_max = 60
            s.sync.request("ses_0")
            await asyncio.wait_for(done.wait(), 8)
            assert received == ["msg_10" if during_priority else "msg_0", "msg_new"]
            assert checks >= 2
            assert not s.sync._window.clean_proof_count
            # The separate inventory may have to renew its older ticket.
            s.sync._retry_min, s.sync._retry_max = 0.002, 0.02
            s.release.set()
            await idle(s)
            assert len(received) == len(set(received)) == len(messages)
            assert s.sync._window.clean_proof_count == 1
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("trigger", ["event", "timer"])
def test_watched_event_refreshes_history_during_slow_inventory(tmp_path, trigger):
    async def run():
        s = await setup(tmp_path, count=1)
        directory = asyncio.Event()
        delivered = asyncio.Event()

        async def mark(value):
            if value == ("read", "/api/session"):
                directory.set()
                await s.release.wait()
            if value == ("strict", "timeline.sync"):
                assert any(
                    item["source"]["itemId"] == "msg_new"
                    for item in s.sent[-1][0]["params"]["items"]
                )
                delivered.set()

        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            await idle(s)
            s.hook = mark
            s.sync._dirty_inventory()
            s.sync._wake.set()
            await until(directory.is_set)
            s.messages = [
                message(),
                message("msg_two"),
                {"type": "user", "id": "msg_new", "time": {"created": 2}, "text": "go"},
            ]
            if trigger == "event":
                s.streams[-1].queue.put_nowait(
                    frame(event("session.step.ended", hint="ses_0"))
                )
            else:
                s.sync._compensate()
                s.sync._wake.set()
            await until(delivered.is_set)
            assert not s.release.is_set()
            s.release.set()
            await idle(s)
        finally:
            await close(s)

    asyncio.run(run())


def test_archive_fills_unseen_slots_before_replaying_earlier_acks(tmp_path):
    async def run():
        messages = [message(f"msg_{i}", f"text {i}") for i in range(253)]
        count = 4

        def replay(request):
            if request.url.path != "/api/session/ses_0/message":
                return None
            query = dict(request.url.params)
            order, raw = query.get("cursor", query.get("order", "asc") + ":0").split(
                ":"
            )
            rows = messages[:count]
            if order == "desc":
                rows.reverse()
            first = int(raw)
            end = first + int(query["limit"])
            return httpx.Response(
                200,
                json=page(
                    *rows[first:end], cursor=f"{order}:{end}" if end < count else None
                ),
            )

        s = await setup(tmp_path, count=1, replay=replay)
        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            await idle(s)
            s.sent.clear()
            count = len(messages)
            # Lost current-connection ACKs require a full replay, but never
            # delivered slots must advance first, even after another restart.
            s.sync._pool._recent_history.clear()
            s.sync.request("ses_0")
            async with asyncio.timeout(45):
                while s.sync._full_pending:
                    await asyncio.sleep(0.01)
            batches = [b for b in s.sent if b[0]["method"] == "timeline.sync"]
            published = [
                item
                for batch in batches
                for unit in batch
                for item in unit["params"]["items"]
                if item["role"] == "assistant"
            ]
            assert published[0]["source"]["itemId"] == "msg_4"
            assert 1 < max(map(len, batches)) <= 16
            assert len(batches[-1]) == 4
            assert [i["source"]["itemId"] for i in published[-4:]] == [
                f"msg_{n}" for n in range(4)
            ]
            assert [
                i["source"]["itemId"]
                for i in sorted(published, key=lambda item: item["orderSeq"])
            ] == [m["id"] for m in messages]
            assert s.sync._window.clean_proof_count == 1
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("expire", [False, True])
def test_priority_replay_preserves_order_and_recovers_from_expired_cursor(
    tmp_path, expire
):
    async def run():
        # A three-page service can return fewer than the requested 100 rows.
        messages = [message(f"msg_{i}") for i in range(32)]
        messages[9] = {
            "id": "msg_9",
            "type": "user",
            "time": {"created": 1},
            "text": "go",
        }
        reads = Counter()

        def replay(request):
            if request.url.path != "/api/session/ses_0/message":
                return None
            query = dict(request.url.params)
            if query.get("order") == "desc":
                return httpx.Response(
                    200, json=page(*messages[:-21:-1], cursor="previous")
                )
            cursor = query.get("cursor", "start")
            reads[cursor] += 1
            if cursor == "previous":
                return httpx.Response(200, json=page(*messages[11::-1]))
            if cursor == "start":
                return httpx.Response(200, json=page(*messages[:8], cursor="middle"))
            if cursor == "middle":
                if expire and reads[cursor] == 2:
                    return httpx.Response(410)
                return httpx.Response(200, json=page(*messages[8:20], cursor="end"))
            assert cursor == "end"
            return httpx.Response(200, json=page(*messages[20:]))

        s = await setup(tmp_path, replay=replay)
        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            async with asyncio.timeout(25):
                while s.sync._full_pending:
                    await asyncio.sleep(0.01)
            rows = [
                item
                for batch in s.sent
                for notice in batch
                if notice["method"] == "timeline.sync"
                for item in notice["params"]["items"]
                if item["role"] in ("user", "assistant")
            ]
            assert rows[0]["source"]["itemId"] == "msg_9"
            assert reads["middle"] == 3 and reads["start"] == 2
            assert [
                i["source"]["itemId"] for i in sorted(rows, key=lambda i: i["orderSeq"])
            ] == [m["id"] for m in messages]
            assert s.sync._window.clean_proof_count == 1
        finally:
            await close(s)

    asyncio.run(run())


def test_explicit_open_overtakes_compensation_during_another_backfill(tmp_path):
    async def run():
        s = await setup(tmp_path, count=6)
        entered = asyncio.Event()
        second = asyncio.Event()

        async def hold(value):
            first = "/api/session/ses_0/message"
            if value == ("read", first) and s.counts[first] == 2:
                # The first session has finished staging, but its backfill
                # has not published yet. The index is free to stage another.
                entered.set()
                await s.release.wait()
            elif value == ("read", "/api/session/ses_1/message"):
                second.set()
            elif value == ("read", "/api/session") or (
                value[0] == "read"
                and value[1] in {f"/api/session/ses_{i}" for i in range(2, 6)}
            ):
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.hook = hold
            s.sync.request("ses_0")
            await until(entered.is_set)
            s.sync._watched["ses_1"] = None
            s.sync._compensate()
            s.sync._state_pending.move_to_end("ses_1")
            s.sync.request("ses_1")
            await until(second.is_set)
            assert not s.release.is_set()
            assert s.sync._pool.worker_count <= 4
            assert any(kind == "state" for _, _, kind in s.sync._inflight.values())
            s.release.set()
            await idle(s)
            assert s.counts["/api/session/ses_1/message"] == 2
        finally:
            await close(s)

    asyncio.run(run())


def test_long_full_history_does_not_block_other_sidebar_state(tmp_path):
    async def run():
        s = await setup(tmp_path)
        entered = asyncio.Event()

        async def hook(value):
            if value == ("read", "/api/session/ses_0/message"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.hook = hook
            s.sync.request("ses_0")
            await until(entered.is_set)
            before = len(s.sent)
            s.streams[-1].queue.put_nowait(frame(event(hint="ses_1")))
            aa = s.identity.session_id(s.source, "ses_1")
            await until(
                lambda: any(
                    i["method"] == "session.state.updated"
                    and i["params"]["sessionId"] == aa
                    for batch in s.sent[before:]
                    for i in batch
                )
            )
            assert not s.release.is_set()
            assert s.sync._pool.worker_count <= 4
        finally:
            await close(s)

    asyncio.run(run())


def test_mismatched_aa_native_and_unknown_mapping_do_zero_native_io(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            for wrong in ("opencode-wrong", s.identity.session_id(s.source, "ses_1")):
                with pytest.raises(RuntimeInvalidRequestError):
                    s.sync.resolve(wrong, "ses_0")
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync.resolve(s.identity.session_id(s.source, "ses_0"), None)
            assert not s.reads and not s.sync._pool.owner_count
            assert (
                s.sync.resolve(s.identity.session_id(s.source, "ses_0"), "ses_0")
                == "ses_0"
            )
        finally:
            await close(s)

    asyncio.run(run())


def test_admission_failure_retries_without_another_event(tmp_path, monkeypatch):
    async def run():
        s = await setup(tmp_path, count=0)
        original = s.sync._pool.submit
        attempts = 0

        def submit(n):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OpenCodeCalibrationCapacity()
            return original(n)

        monkeypatch.setattr(s.sync._pool, "submit", submit)
        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_extra")
            await until(lambda: attempts >= 2)
            await idle(s)
            assert s.sync.state("ses_extra") is not None
        finally:
            await close(s)

    asyncio.run(run())


def test_404_full_requests_rotate_and_do_not_starve_state_or_remaining_full(tmp_path):
    async def run():
        s = await setup(tmp_path, count=6)
        try:
            await connect(s)
            await idle(s)
            s.status.update({f"ses_{i}": 404 for i in range(4)})
            for n in s.natives:
                s.sync.request(n)
            await idle(s)
            assert s.counts["/api/session/ses_4/message"] == 2
            assert s.counts["/api/session/ses_5/message"] == 2
            assert not s.sync._full_pending
        finally:
            await close(s)

    asyncio.run(run())


def test_event_fence_automatically_rebuilds_watched_full_cache(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            await idle(s)
            assert s.sync.state("ses_0") is not None
            s.streams[-1].queue.put_nowait(frame(event(hint="ses_0")))
            await until(lambda: s.counts["/api/session/ses_0/message"] >= 4)
            await idle(s)
            assert s.sync.state("ses_0") is not None
            assert s.sync._window.buffered_events == 0
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("during_read", [False, True])
def test_explicit_session_resync_replays_acks_without_touching_others(
    tmp_path, during_read
):
    async def run():
        s = await setup(tmp_path, count=2, runtime=True)
        entered = asyncio.Event()

        async def hold(value):
            if value == ("read", "/api/session/ses_0/message"):
                entered.set()
                await s.release.wait()

        def published():
            return [
                b[0]["params"]["sessionId"]
                for b in s.sent
                if b[0]["method"] == "timeline.sync"
            ]

        try:
            await connect(s)
            await idle(s)
            for native_id in s.natives:
                s.sync.request(native_id)
            await idle(s)
            before = published()
            assert len(before) == 4
            aa = s.identity.session_id(s.source, "ses_0")
            if during_read:
                s.hook = hold
                s.sync.request("ses_0")
                await until(entered.is_set)
            await s.runtime.resynchronize(aa, "ses_0")
            await s.runtime.resynchronize(aa, "ses_0")
            s.sync.request("ses_1")
            s.release.set()
            await idle(s)
            assert published() == [*before, aa, aa]
            assert not s.sync._resend
        finally:
            s.release.set()
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("late", [True, False])
def test_slow_watched_history_leaves_capacity_for_sidebar_states(tmp_path, late):
    async def run():
        s = await setup(tmp_path, count=10)
        entered = asyncio.Event()

        async def hold(value):
            if value == ("read", "/api/session/ses_0/message"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.hook = hold
            for native_id in s.natives:
                s.sync.request(native_id)
                if not late:
                    s.sync._state_pending[native_id] = s.sync._version
            s.sync._next_kind = "full"
            await until(entered.is_set)
            if late:
                for native_id in s.natives[3:]:
                    s.streams[-1].queue.put_nowait(frame(event(hint=native_id)))
            await until(
                lambda: all(s.counts[f"/api/session/{n}"] >= 2 for n in s.natives)
            )
            assert s.counts["/api/session"] == 1
            s.release.set()
            await idle(s)
            assert all(s.counts[f"/api/session/{n}/message"] == 2 for n in s.natives)
        finally:
            s.release.set()
            await close(s)

    asyncio.run(run())


def test_runtime_allows_writes_by_default_but_imports_require_takeover(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1, runtime=True)
        try:
            assert s.runtime.sync_mode == "events" and s.sync is not None
            await connect(s)
            await idle(s)
            aa = s.identity.session_id(s.source, "ses_0")
            assert await s.runtime.get_session_state(aa) is not None
            await idle(s)
            assert await s.runtime.get_session_state(aa, "ses_0") is not None
            assert (await s.runtime.get_session_notice_snapshot(aa))["scope"][
                "sessionId"
            ] == aa
            caps = await s.runtime.get_runtime_capabilities()
            assert caps.metadata["synchronizationReady"]
            assert caps.metadata["readOnly"] is False
            assert "session.send_message" in {
                cap.capability_id for cap in caps.capabilities if cap.available
            }
            imported = await s.runtime.get_session_capabilities(aa, "ses_0")
            assert imported.metadata["readOnly"] is True
            assert not any(
                cap.available or cap.allowed for cap in imported.capabilities
            )
            with pytest.raises(RuntimeConflictError, match="takeover"):
                await s.runtime.start_turn(
                    aa, "ses_0", "test", client_message_id="test"
                )
            with pytest.raises(RuntimeInvalidRequestError):
                await s.runtime.resynchronize(None, "ses_0")
            await s.runtime.resynchronize(aa, "ses_0")
            await idle(s)
        finally:
            await close(s)
        assert s.runtime._client is s.runtime._sync is None

    asyncio.run(run())


@pytest.mark.parametrize("flag", ["0", "", "invalid"])
def test_explicit_readonly_disables_runtime_writes_but_keeps_sync(tmp_path, flag):
    async def run():
        s = await setup(
            tmp_path,
            count=1,
            runtime=True,
            environment={"AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES": flag},
        )
        try:
            await connect(s)
            await idle(s)
            caps = await s.runtime.get_runtime_capabilities()
            assert caps.metadata["synchronizationReady"]
            assert caps.metadata["readOnly"] is True
            assert caps.capabilities and not any(
                cap.available for cap in caps.capabilities
            )
            aa = s.identity.session_id(s.source, "ses_0")
            assert await s.runtime.get_session_state(aa, "ses_0") is not None
            with pytest.raises(RuntimeUnavailableError, match="writes are disabled"):
                await s.runtime.create_and_start_session(
                    aa, "test", cwd=str(tmp_path), client_message_id="test"
                )
        finally:
            await close(s)

    asyncio.run(run())


def test_concurrent_rpc_readers_get_their_sealed_state_before_eviction(tmp_path):
    async def run():
        s = await setup(tmp_path, count=8, runtime=True)
        try:
            await connect(s)
            await idle(s)
            states = await asyncio.gather(
                *(
                    s.runtime.get_session_state(
                        s.identity.session_id(s.source, native), native
                    )
                    for native in s.natives
                )
            )
            assert all(value and value.status == "error" for value in states)
            assert not s.sync._state_waiters
        finally:
            await close(s)

    asyncio.run(run())


def test_six_session_eviction_rejoins_sealed_read_on_first_rpc(tmp_path):
    async def run():
        s = await setup(tmp_path, count=6, runtime=True)
        try:
            await connect(s)
            await idle(s)
            for native_id in s.natives:
                s.sync.request(native_id)
                await idle(s)
            assert "ses_0" not in s.sync._pool._entries
            aa = s.identity.session_id(s.source, "ses_0")
            before = s.counts["/api/session/ses_0/message"]
            values = await asyncio.gather(
                *(s.runtime.get_session_state(aa) for _ in range(8))
            )
            assert all(value.status == "error" for value in values)
            assert s.counts["/api/session/ses_0/message"] == before + 2
            assert not s.sync._state_waiters
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("conflict", ["pid", "version", "anchor", "empty"])
def test_reconnect_quarantines_ambiguous_or_changed_source_and_drains(
    tmp_path, conflict
):
    async def run():
        s = await setup(tmp_path, count=0 if conflict == "empty" else 1)
        try:
            await connect(s)
            await idle(s)
            if conflict == "pid":
                s.pid += 1
            elif conflict == "version":
                s.version = "2.2.6"
            elif conflict == "anchor":
                s.status["ses_0"] = 404
            s.streams[0].queue.put_nowait(None)
            await until(lambda: s.sync._terminal and s.sync._pool._closed)
            assert len(s.streams) == 1
            assert s.sync._pool.worker_count == 0
            with pytest.raises((SourceIdentityError, OpenCodeCalibrationChanged)):
                s.sync.resolve("bad", "ses_0")
        finally:
            await close(s)

    asyncio.run(run())
