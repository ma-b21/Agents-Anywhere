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
from test_opencode_identity import TARGET, challenge, never_fetch
from test_opencode_missing_publish import rebound_host
from test_opencode_timeline_index import layout
from test_opencode_timeline_parts import setup as parts_setup
from test_opencode_timeline_receipts import saved

from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtime_protocol.notice_snapshot_contract import validate_notice_snapshot
from connector.runtimes.opencode import session_calibration as module
from connector.runtimes.opencode.checkpoints import (
    CHECKPOINT_KEY,
    OpenCodeCheckpointError,
)
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.identity import (
    SOURCE_IDENTITY_KEY,
    SourceIdentityError,
    SourceTarget,
)
from connector.runtimes.opencode.session_calibration import SessionCalibrationOwner
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.timeline_index import OpenCodeIndexError
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY
from connector.runtimes.opencode.window import LiveEventWindow, WindowLimits
from connector.server.runtime_host import ConnectorRuntimeHost

METHODS = ("session.meta.upsert", "session.source.updated", "session.state.updated")
NOT_READY = (
    NoticeSnapshotNotReady,
    OpenCodeCalibrationChanged,
    SourceIdentityError,
    OpenCodeIndexError,
)


async def setup(
    tmp_path,
    *,
    pending=True,
    native="ses_one",
    shared=None,
    window_limits=None,
    snapshot_bytes=1024 * 1024,
):
    if shared is None:
        kv, index, ledger, args = await parts_setup(tmp_path)
        window = LiveEventWindow(window_limits)
        window.open()
        publication_lock, history_lock = asyncio.Lock(), asyncio.Lock()
    else:
        kv, index, ledger, args = (
            shared.kv,
            shared.index,
            shared.ledger,
            shared.args,
        )
        window = shared.window
        publication_lock, history_lock = shared.publication_lock, shared.history_lock
        layout(index, args["source"], ["msg_one", "msg_two"], native=native)
    state = SimpleNamespace(
        hook=None,
        meta_reject=None,
        timeline_reject=False,
        notice_outcomes=None,
        history=None,
        owner=None,
    )
    events, strict_sent, notice_sent, reads = [], [], [], []
    counts = Counter()
    values = {}
    for suffix, name in (
        ("", "session.failed"),
        ("/inbox", "inbox"),
        ("/permission", "permission.pending"),
        ("/form", "forms.pending"),
    ):
        value = fixture(name)["response"]["json"]
        values[f"/api/session/{native}{suffix}"] = json.loads(
            json.dumps(value).replace("ses_fixture_a", native)
        )
    values["/api/session/active"] = {"data": {}}
    if not pending:
        for suffix in ("permission", "form"):
            values[f"/api/session/{native}/{suffix}"] = {"data": []}

    async def event(value):
        events.append(value)
        if state.hook:
            await state.hook(value)

    async def handle(request):
        assert request.method == "GET" and not await request.aread()
        path = request.url.path
        counts[path] += 1
        reads.append(path)
        await event(("read", path, counts[path]))
        if path == f"/api/session/{native}/message":
            assert dict(request.url.params) == {"limit": "100", "order": "asc"}
            value = (
                state.history[counts[path] - 1]
                if state.history is not None
                else page(message(), message("msg_two"))
            )
        else:
            assert not request.url.query
            value = values[path]
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    client = OpenCodeClient(
        OpenCodeEndpoint(TARGET.connection_generation[2]),
        transport=httpx.MockTransport(handle),
    )

    async def strict(notifications):
        methods = tuple(item["method"] for item in notifications)
        for item in notifications:
            params = item["params"]
            assert params["runtime"] == "opencode"
            assert params["runtimeId"] == args["runtime_id"]
            assert params["sessionId"] == args["identity"].session_id(
                args["source"], native
            )
        if methods == METHODS:
            entry = next(
                entry
                for entry in kv.values[CHECKPOINT_KEY]["entries"]
                if entry["sessionId"]
                == args["identity"].session_id(args["source"], native)
            )
            assert set(entry["pending"]) == {"meta", "source", "state"}
        else:
            for item in notifications:
                for projected in item["params"]["items"]:
                    row = next(
                        row
                        for row in saved(index)
                        if row["item"] == projected["id"].removeprefix("opencode-item-")
                    )
                    assert row["pending_revision"] == projected["revision"]
        strict_sent.append(copy.deepcopy(notifications))
        await event(("strict", "meta" if methods == METHODS else "timeline"))
        reject = state.meta_reject if methods == METHODS else None
        if methods != METHODS and state.timeline_reject:
            reject = 0
        return {
            "accepted": len(notifications) - (reject is not None),
            "rejected": (
                [
                    {
                        "index": reject,
                        "method": methods[reject],
                        "code": "unavailable",
                    }
                ]
                if reject is not None
                else []
            ),
        }

    async def deliver(items):
        operation = items[0]["operation"]
        if operation == "upsert":
            for item in items:
                entry = kv.values[state.owner._notices._key]["entries"][
                    item["notice"]["noticeId"]
                ]
                assert entry["dirty"] and entry["deliveryId"] == item["deliveryId"]
        notice_sent.append(copy.deepcopy(items))
        await event(("notice", operation))
        return receipt(
            items,
            outcomes=state.notice_outcomes if operation == "upsert" else None,
        )["results"]

    notifier, fallback = AsyncMock(), AsyncMock()
    base = ConnectorRuntimeHost(
        "conn_test",
        notifier,
        AsyncMock(),
        ingest_notifications=fallback,
        strict_ingest_notifications=strict,
        notice_delivery=deliver,
    )
    base._runtime_kv = kv
    host = RuntimeInstanceHost(
        base, RuntimeInstanceSpec(args["runtime_id"], "opencode", "Open")
    )
    owner_args = {
        "client": client,
        "index": index,
        "host": host,
        "identity": args["identity"],
        "source": args["source"],
        "window": window,
        "native_session_id": native,
        "runtime_id": args["runtime_id"],
        "session_lock": asyncio.Lock(),
        "history_lock": history_lock,
        "publication_lock": publication_lock,
        "snapshot_bytes": snapshot_bytes,
    }
    owner = SessionCalibrationOwner(**owner_args)
    state.owner = owner
    return SimpleNamespace(
        kv=kv,
        index=index,
        ledger=ledger,
        args=args,
        owner_args=owner_args,
        native=native,
        owner=owner,
        window=window,
        client=client,
        host=host,
        publication_lock=publication_lock,
        history_lock=history_lock,
        session_lock=owner_args["session_lock"],
        state=state,
        values=values,
        events=events,
        strict_sent=strict_sent,
        notice_sent=notice_sent,
        reads=reads,
        counts=counts,
        notifier=notifier,
        fallback=fallback,
    )


async def close(*states, replacements=()):
    for resource in (*[s.client for s in states], *replacements):
        await resource.aclose()
        assert resource._closed and not resource._responses


def assert_unready(s):
    with pytest.raises(NOT_READY):
        s.owner.snapshot()
    assert s.native in s.window.dirty_sessions
    assert s.window.runtime_dirty
    assert not s.session_lock.locked() and not s.history_lock.locked()
    assert not s.publication_lock.locked() and not s.client._responses


@pytest.mark.parametrize("pending", [False, True])
def test_real_rest_reconcilers_scoped_host_and_outbox_seal_only_whole_session(
    tmp_path, pending
):
    async def run():
        s = await setup(tmp_path, pending=pending)
        try:
            with pytest.raises(NoticeSnapshotNotReady):
                s.owner.snapshot()
            result = await s.owner.reconcile()
            assert result.ready and result.reason is None
            assert result.meta_acknowledged and result.history_read_complete
            assert (
                result.history_representation_complete and result.notice_snapshot_ready
            )
            assert result.session_id == s.args["identity"].session_id(
                s.args["source"], s.native
            )
            value = validate_notice_snapshot(s.owner.snapshot())
            assert len(value["notices"]) == (2 if pending else 0)
            assert len(value["watermarks"]) == (2 if pending else 0)
            assert value["scope"] == {
                "runtime": "opencode",
                "runtimeId": s.args["runtime_id"],
                "sessionId": result.session_id,
                "sourceNamespace": s.host.session_namespace,
            }
            assert s.window.dirty_sessions == () and s.window.clean_proof_count == 1
            assert s.window.runtime_dirty and s.window.ticket_count == 0
            assert s.kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"] is False
            assert len(s.strict_sent) == 3
            assert s.events[:6] == [
                ("read", f"/api/session/{s.native}", 1),
                ("read", "/api/session/active", 1),
                ("read", f"/api/session/{s.native}/inbox", 1),
                ("read", f"/api/session/{s.native}/permission", 1),
                ("read", f"/api/session/{s.native}/form", 1),
                ("strict", "meta"),
            ]
            assert [items[0]["operation"] for items in s.notice_sent] == (
                ["admit", "reset", "upsert"] if pending else ["admit", "reset"]
            )
            s.notifier.assert_not_awaited()
            s.fallback.assert_not_awaited()
        finally:
            await close(s)

    asyncio.run(run())


def test_confirmed_interactions_do_not_wait_for_history_or_survive_invalidation(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path, pending=True)
        owner = SessionCalibrationOwner(**s.owner_args, interactions_enabled=True)
        s.state.owner = owner
        entered, resume = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("read", f"/api/session/{s.native}/message", 1):
                entered.set()
                await resume.wait()

        s.state.hook = hook
        task = asyncio.create_task(owner.reconcile())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert len(validate_notice_snapshot(owner.snapshot())["notices"]) == 2
            assert s.window.clean_proof_count == 0
            with pytest.raises(NoticeSnapshotNotReady):
                owner.state_snapshot()
            owner.invalidate()
            with pytest.raises(NoticeSnapshotNotReady):
                owner.snapshot()
            resume.set()
            with pytest.raises(OpenCodeCalibrationChanged):
                await task
        finally:
            resume.set()
            await asyncio.gather(task, return_exceptions=True)
            await close(s)

    asyncio.run(run())


def test_snapshot_detached_and_does_not_reenter_child_after_ticket_sealed(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path)
        try:
            assert (await s.owner.reconcile()).ready
            original = s.owner.snapshot()
            first = s.owner.snapshot()
            first["notices"][0]["title"] = "changed"
            first["watermarks"].clear()
            first["scope"]["runtimeId"] = "changed"
            with pytest.raises(NOT_READY):
                s.owner._notices.snapshot()
            monkeypatch.setattr(
                s.owner._notices,
                "snapshot",
                lambda: pytest.fail("Sealed owner reentered revoked child ticket"),
            )
            assert s.owner.snapshot() == original
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("rejected", [0, 1, 2])
def test_partial_meta_receipts_never_clean_or_read_history(tmp_path, rejected):
    async def run():
        s = await setup(tmp_path)
        s.state.meta_reject = rejected
        try:
            result = await s.owner.reconcile()
            assert not result.ready and result.reason == "meta_incomplete"
            assert not result.meta_acknowledged
            assert not any(path.endswith("/message") for path in s.reads)
            assert s.notice_sent == []
            row = s.kv.values[CHECKPOINT_KEY]["entries"][0]
            assert len(row["acked"]) == 2 and len(row["pending"]) == 1
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["receipt", "changed_ids"])
def test_history_not_complete_never_reaches_notices_or_seal(tmp_path, kind):
    async def run():
        s = await setup(tmp_path)
        if kind == "receipt":
            s.state.timeline_reject = True
        else:
            s.state.history = [page(message(), message("msg_two")), page(message())]
        try:
            result = await s.owner.reconcile()
            assert not result.ready and result.reason == "history_incomplete"
            assert not result.has_snapshots
            assert result.meta_acknowledged
            assert s.notice_sent == []
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("gap", ["history_partial", "history_oversized"])
@pytest.mark.parametrize(
    "end", ["new_event", "evict", "new_ticket", "light_read", "bad_notice"]
)
def test_history_gap_keeps_verified_controls_only_until_the_next_change(
    tmp_path, monkeypatch, gap, end
):
    async def run():
        s = await setup(tmp_path)
        if gap == "history_partial":
            unknown = message()
            unknown["content"] = [{"type": "future-native-part"}]
            s.state.history = [page(unknown, message("msg_two"))] * 2
        else:

            async def oversized(*args, **kwargs):
                raise module.OpenCodeIncompleteError(
                    upstream_code="opencode_response_too_large"
                )

            monkeypatch.setattr(s.owner._history, "reconcile", oversized)
        if end == "bad_notice":
            s.state.notice_outcomes = ["published", "rejected"]
        try:
            result = await s.owner.reconcile()
            assert not result.ready
            assert s.window.clean_proof_count == 0
            assert s.native in s.window.dirty_sessions
            if end == "bad_notice":
                assert not result.has_snapshots
                assert_unready(s)
                return
            assert (
                result.has_snapshots and result.controls_only and result.reason == gap
            )
            assert result.history_read_complete == (gap == "history_partial")
            assert not result.history_representation_complete
            assert result.meta_acknowledged and result.notice_snapshot_ready
            assert len(validate_notice_snapshot(s.owner.snapshot())["notices"]) == 2
            assert s.owner.state_snapshot().metadata["historyGap"] == gap
            assert s.owner._proof is None
            if end == "evict":
                s.owner.release_cache()
                assert s.window.ticket_count == 0
            elif end == "new_event":
                s.window.append(
                    {"type": "session.step.ended", "data": {"sessionID": s.native}},
                    session_id=s.native,
                )
            elif end == "new_ticket":
                successor = s.window.begin_session(s.native)
                s.owner.release_cache()
                assert s.window.is_current(successor)
            else:
                await s.owner.publish_state()
                assert s.window.ticket_count == 0
            assert_unready(s)
            with pytest.raises(NOT_READY):
                s.owner.state_snapshot()
        finally:
            await close(s)

    asyncio.run(run())


def test_notice_partial_receipt_preserves_dirty_and_has_no_snapshot(tmp_path):
    async def run():
        s = await setup(tmp_path)
        s.state.notice_outcomes = ["published", "rejected"]
        try:
            result = await s.owner.reconcile()
            assert not result.ready and result.reason == "notice_incomplete"
            assert result.meta_acknowledged and result.history_read_complete
            assert not result.notice_snapshot_ready
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("first_pending", [False, True])
def test_pending_disagreement_does_not_claim_cross_rest_atomicity(
    tmp_path, first_pending
):
    async def run():
        s = await setup(tmp_path, pending=first_pending)

        async def hook(event):
            if event == ("strict", "meta"):
                for suffix, name in (
                    ("permission", "permission.pending"),
                    ("form", "forms.pending"),
                ):
                    value = (
                        {"data": []}
                        if first_pending
                        else fixture(name)["response"]["json"]
                    )
                    s.values[f"/api/session/{s.native}/{suffix}"] = json.loads(
                        json.dumps(value).replace("ses_fixture_a", s.native)
                    )

        s.state.hook = hook
        try:
            result = await s.owner.reconcile()
            assert not result.ready and result.reason == "pending_mismatch"
            assert result.notice_snapshot_ready
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("pending", [False, True])
def test_snapshot_budget_counts_complete_envelope_without_truncation(tmp_path, pending):
    async def run():
        s = await setup(tmp_path, pending=pending, snapshot_bytes=1)
        try:
            result = await s.owner.reconcile()
            assert not result.ready and result.reason == "snapshot_capacity"
            assert result.notice_snapshot_ready
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["event", "ticket", "legacy_aba", "reset", "layout", "proof_fifo"]
)
def test_snapshot_needs_original_proof_and_layout_not_just_clean_bit(tmp_path, kind):
    async def run():
        s = await setup(tmp_path, window_limits=WindowLimits(max_tickets=1))
        try:
            assert (await s.owner.reconcile()).ready
            if kind in {"event", "legacy_aba"}:
                s.window.append({"type": "changed", "data": {}}, session_id=s.native)
                if kind == "legacy_aba":
                    ticket = s.window.begin_session(s.native)
                    assert s.window.mark_session_reconciled(ticket)
                    assert s.native not in s.window.dirty_sessions
            elif kind == "ticket":
                s.window.begin_session(s.native)
            elif kind == "reset":
                s.window.require_runtime_reconcile()
            elif kind == "layout":
                layout(s.index, s.args["source"], ["msg_one", "msg_two"])
            else:
                ticket = s.window.begin_session("ses_other")
                assert s.window.seal_session(ticket) is not None
                assert s.native not in s.window.dirty_sessions
            with pytest.raises(NOT_READY):
                s.owner.snapshot()
        finally:
            await close(s)

    asyncio.run(run())


def test_copied_begin_ticket_is_not_an_owner_capability(tmp_path, monkeypatch):
    async def run():
        s = await setup(tmp_path)
        original = s.window.begin_session
        registered = []

        def copied(native):
            ticket = original(native)
            registered.append(ticket)
            return replace(ticket)

        monkeypatch.setattr(s.window, "begin_session", copied)
        try:
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.owner.reconcile()
            assert s.reads == [] and s.strict_sent == s.notice_sent == []
            assert s.window.is_current(registered[0])
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


def test_invalidate_is_io_free_and_old_owner_cannot_revoke_new_owner_proof(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            assert (await s.owner.reconcile()).ready
            old = s.owner
            before = (s.kv.writes, len(s.events), len(s.reads))
            old.invalidate()
            assert before == (s.kv.writes, len(s.events), len(s.reads))
            assert_unready(s)
            replacement = SessionCalibrationOwner(**s.owner_args)
            s.owner = s.state.owner = replacement
            assert (await replacement.reconcile()).ready
            new_snapshot = replacement.snapshot()
            old.invalidate()
            with pytest.raises(NOT_READY):
                old.snapshot()
            assert replacement.snapshot() == new_snapshot
            assert s.native not in s.window.dirty_sessions
        finally:
            await close(s)

    asyncio.run(run())


AWAIT_STAGES = (
    ("read", "/api/session/ses_one", 1),
    ("read", "/api/session/active", 1),
    ("read", "/api/session/ses_one/inbox", 1),
    ("read", "/api/session/ses_one/permission", 1),
    ("read", "/api/session/ses_one/form", 1),
    ("strict", "meta"),
    ("read", "/api/session/ses_one/message", 1),
    ("read", "/api/session/ses_one/message", 2),
    ("strict", "timeline"),
    ("notice", "admit"),
    ("notice", "reset"),
    ("read", "/api/session/ses_one/permission", 2),
    ("read", "/api/session/ses_one/form", 2),
    ("notice", "upsert"),
)


@pytest.mark.parametrize(
    "stage", AWAIT_STAGES, ids=lambda stage: ":".join(map(str, stage))
)
@pytest.mark.parametrize("action", ["cancel", "invalidate"])
def test_each_real_rest_and_host_await_revokes_only_owned_attempt(
    tmp_path, stage, action
):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == stage:
                reached.set()
                await release.wait()

        s.state.hook = hook
        task = asyncio.create_task(s.owner.reconcile())
        try:
            await asyncio.wait_for(reached.wait(), timeout=5)
            original = s.window._tickets[s.native]
            if action == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                before = (s.kv.writes, len(s.events), len(s.reads))
                s.owner.invalidate()
                assert before == (s.kv.writes, len(s.events), len(s.reads))
                assert not s.window.is_current(original)
                release.set()
                with pytest.raises(OpenCodeCalibrationChanged):
                    await task
            assert not s.window.is_current(original)
            assert_unready(s)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await close(s)

    asyncio.run(run())


def test_cancelled_waiter_cannot_invalidate_running_owner(tmp_path):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("strict", "meta"):
                reached.set()
                await release.wait()

        s.state.hook = hook
        running = asyncio.create_task(s.owner.reconcile())
        waiter = None
        try:
            await asyncio.wait_for(reached.wait(), timeout=5)
            original = s.window._tickets[s.native]
            waiter = asyncio.create_task(s.owner.reconcile())
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert s.window.is_current(original)
            release.set()
            assert (await running).ready
            assert s.owner.snapshot()["complete"]
        finally:
            release.set()
            for task in (running, waiter):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *[task for task in (running, waiter) if task is not None],
                return_exceptions=True,
            )
            await close(s)

    asyncio.run(run())


def test_invalidated_queued_call_cannot_begin_a_new_ticket_or_clean(tmp_path):
    async def run():
        s = await setup(tmp_path)
        await s.session_lock.acquire()
        task = asyncio.create_task(s.owner.reconcile())
        try:
            await asyncio.sleep(0)
            s.owner.invalidate()
            serial = s.window._serial
            s.session_lock.release()
            with pytest.raises(OpenCodeCalibrationChanged):
                await task
            assert s.window._serial == serial
            assert s.reads == s.strict_sent == s.notice_sent == []
            with pytest.raises(NOT_READY):
                s.owner.snapshot()
        finally:
            if s.session_lock.locked():
                s.session_lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["history", "publication"])
@pytest.mark.parametrize("action", ["cancel", "invalidate"])
def test_waiting_for_runtime_owned_lock_preserves_no_false_ready(
    tmp_path, kind, action
):
    async def run():
        s = await setup(tmp_path)
        lock = getattr(s, f"{kind}_lock")
        await lock.acquire()
        task = asyncio.create_task(s.owner.reconcile())
        try:
            # Poll event-loop turns only: no wall-time sleeps or service traffic.
            for _ in range(100):
                await asyncio.sleep(0)
                if s.session_lock.locked() and s.window.ticket_count:
                    break
            assert s.session_lock.locked()
            if kind == "history":
                for _ in range(100):
                    await asyncio.sleep(0)
                    if ("strict", "meta") in s.events:
                        break
                assert ("strict", "meta") in s.events
            if action == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                s.owner.invalidate()
                lock.release()
                with pytest.raises(OpenCodeCalibrationChanged):
                    await task
            if lock.locked():
                lock.release()
            assert_unready(s)
        finally:
            if lock.locked():
                lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await close(s)

    asyncio.run(run())


def test_notice_wait_cannot_substitute_new_layout_for_history_result(tmp_path):
    async def run():
        s = await setup(tmp_path)

        async def hook(event):
            if event == ("notice", "admit"):
                layout(s.index, s.args["source"], ["msg_one", "msg_two"])

        s.state.hook = hook
        try:
            with pytest.raises((OpenCodeCalibrationChanged, OpenCodeIndexError)):
                await s.owner.reconcile()
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    ["client", "endpoint", "limits", "closed", "host", "source", "source_rotate"],
)
def test_ready_snapshot_rechecks_original_objects_and_source_generation(tmp_path, kind):
    async def run():
        s = await setup(tmp_path)
        replacements = []
        try:
            assert (await s.owner.reconcile()).ready
            if kind == "client":
                replacement = OpenCodeClient(
                    s.client.endpoint,
                    limits=s.client.limits,
                    transport=httpx.MockTransport(
                        lambda _: pytest.fail("Snapshot attempted native read")
                    ),
                )
                replacements.append(replacement)
                s.owner._client = replacement
            elif kind == "endpoint":
                s.client._endpoint = replace(s.client.endpoint)
            elif kind == "limits":
                s.client.limits = replace(s.client.limits)
            elif kind == "closed":
                await s.client.aclose()
            elif kind == "host":
                s.owner._host = replace(s.host)
            elif kind == "source":
                s.owner._source = replace(s.args["source"])
            else:
                target = SourceTarget(
                    "other-registration",
                    ("new", 124, "http://127.0.0.1:43211", "2.2.5"),
                )
                request = await challenge(s.args["identity"], target)
                await s.args["identity"].calibrate(
                    target,
                    never_fetch,
                    decision="new",
                    confirmation=request.challenge_token,
                )
            with pytest.raises(NOT_READY):
                s.owner.snapshot()
        finally:
            await close(s, replacements=replacements)

    asyncio.run(run())


@pytest.mark.parametrize(
    "field",
    ["connector_id", "runtime_type", "runtime_id", "source_key", "session_namespace"],
)
@pytest.mark.parametrize("stage", ["meta", "timeline", "upsert", "snapshot"])
def test_host_five_field_scope_never_rebinds_after_await_or_clean(
    tmp_path, field, stage
):
    async def run():
        s = await setup(tmp_path)
        event_to_change = {
            "meta": ("strict", "meta"),
            "timeline": ("strict", "timeline"),
            "upsert": ("notice", "upsert"),
        }.get(stage)

        async def hook(event):
            if event == event_to_change:
                s.owner._host = rebound_host(s, field)

        s.state.hook = hook
        try:
            if stage == "snapshot":
                assert (await s.owner.reconcile()).ready
                s.owner._host = rebound_host(s, field)
                with pytest.raises((OpenCodeCalibrationChanged, ValueError)):
                    s.owner.snapshot()
            else:
                with pytest.raises((OpenCodeCalibrationChanged, ValueError)):
                    await s.owner.reconcile()
                assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("budget", [True, 0, -1, 0.5, 1024 * 1024 + 1])
def test_owner_snapshot_budget_cannot_be_disabled_or_raised(tmp_path, budget):
    async def run():
        s = await setup(tmp_path)
        try:
            with pytest.raises(ValueError):
                SessionCalibrationOwner(**{**s.owner_args, "snapshot_bytes": budget})
            assert s.reads == []
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "left,right",
    [
        ("session_lock", "history_lock"),
        ("session_lock", "publication_lock"),
        ("history_lock", "publication_lock"),
    ],
)
def test_owner_requires_three_distinct_locks(tmp_path, left, right):
    async def run():
        s = await setup(tmp_path)
        try:
            with pytest.raises(ValueError):
                SessionCalibrationOwner(**{**s.owner_args, right: s.owner_args[left]})
            assert s.reads == []
        finally:
            await close(s)

    asyncio.run(run())


def test_two_owners_share_checkpoint_without_losing_each_others_rows(tmp_path):
    async def run():
        one = await setup(tmp_path)
        two = await setup(tmp_path, native="ses_two", shared=one)
        try:
            first, second = await asyncio.gather(
                one.owner.reconcile(), two.owner.reconcile()
            )
            assert first.ready and second.ready
            assert first.session_id != second.session_id
            for s in (one, two, one, two):
                assert (await s.owner.reconcile()).ready
                entries = s.kv.values[CHECKPOINT_KEY]["entries"]
                assert {entry["sessionId"] for entry in entries} == {
                    first.session_id,
                    second.session_id,
                }
                assert all(
                    set(entry["acked"]) == {"meta", "source", "state"}
                    and entry["pending"] == {}
                    for entry in entries
                )
                assert one.owner.snapshot()["complete"]
                assert two.owner.snapshot()["complete"]
        finally:
            await close(one, two)

    asyncio.run(run())


def test_checkpoint_store_failure_fences_other_owner_without_more_publication(tmp_path):
    async def run():
        one = await setup(tmp_path)
        two = await setup(tmp_path, native="ses_two", shared=one)
        try:
            assert (await two.owner.reconcile()).ready
            before = copy.deepcopy(one.kv.values[CHECKPOINT_KEY])
            one.kv.set_error = True
            with pytest.raises(
                (
                    OpenCodeProjectionUnavailable,
                    SourceIdentityError,
                    OpenCodeCheckpointError,
                )
            ):
                await one.owner.reconcile()
            assert one.strict_sent == []
            assert one.kv.values[CHECKPOINT_KEY] == before
            one.kv.set_error = False
            with pytest.raises(NOT_READY):
                two.owner.snapshot()
            sent = len(two.strict_sent)
            with pytest.raises((OpenCodeCalibrationChanged, SourceIdentityError)):
                await two.owner.reconcile()
            assert len(two.strict_sent) == sent
        finally:
            one.kv.set_error = False
            await close(one, two)

    asyncio.run(run())


def test_complete_ack_join_may_preserve_explicitly_uncertain_native_state(tmp_path):
    async def run():
        s = await setup(tmp_path, pending=False)
        native = s.values[f"/api/session/{s.native}"]["data"]
        native["time"]["busy"] = native["time"]["idle"]
        s.values[f"/api/session/{s.native}/inbox"] = {"data": []}
        try:
            result = await s.owner.reconcile()
            assert result.ready and result.state_calibrated is False
            state = s.strict_sent[0][2]["params"]
            assert state["status"] == "disconnected"
            assert state["metadata"]["activityCalibrated"] is True
            assert state["metadata"]["stateCalibrated"] is False
            assert s.owner.snapshot()["complete"]
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("error_kind", ["known", "unknown", "cancel"])
def test_seal_tail_exception_revokes_proof_cache_but_keeps_accepted_disk_facts(
    tmp_path, monkeypatch, error_kind
):
    async def run():
        s = await setup(tmp_path)
        actual_result = module.SessionCalibrationResult
        observed = []

        def fail_after_seal(*args):
            if args[1] is True:
                assert s.window.clean_proof_count == 1
                assert s.owner._snapshot is not None
                observed.append(True)
                if error_kind == "known":
                    raise OpenCodeCalibrationChanged()
                if error_kind == "unknown":
                    raise RuntimeError("private-prompt-and-password")
                raise asyncio.CancelledError()
            return actual_result(*args)

        monkeypatch.setattr(module, "SessionCalibrationResult", fail_after_seal)
        expected = {
            "known": OpenCodeCalibrationChanged,
            "unknown": OpenCodeProjectionUnavailable,
            "cancel": asyncio.CancelledError,
        }[error_kind]
        try:
            with pytest.raises(expected) as caught:
                await s.owner.reconcile()
            assert observed == [True]
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert "private-prompt" not in str(caught.value)
            assert s.window.clean_proof_count == 0 and s.owner._snapshot is None
            row = s.kv.values[CHECKPOINT_KEY]["entries"][0]
            assert set(row["acked"]) == {"meta", "source", "state"}
            assert row["pending"] == {}
            assert all(row["accepted_revision"] is not None for row in saved(s.index))
            entries = s.kv.values[s.owner._notices._key]["entries"]
            assert len(entries) == 2 and all(
                not row["dirty"] for row in entries.values()
            )
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


def test_old_cancelled_task_cleanup_cannot_revoke_replacement_clean_proof(tmp_path):
    async def run():
        s = await setup(tmp_path)
        reached, release = asyncio.Event(), asyncio.Event()

        async def hook(event):
            if event == ("strict", "meta"):
                reached.set()
                await release.wait()

        s.state.hook = hook
        task = asyncio.create_task(s.owner.reconcile())
        try:
            await asyncio.wait_for(reached.wait(), timeout=5)
            s.owner.invalidate()
            replacement_ticket = s.window.begin_session(s.native)
            replacement_proof = s.window.seal_session(replacement_ticket)
            assert replacement_proof is not None
            release.set()
            with pytest.raises(OpenCodeCalibrationChanged):
                await task
            assert s.window.is_sealed(replacement_proof)
            assert s.native not in s.window.dirty_sessions
            with pytest.raises(NoticeSnapshotNotReady):
                s.owner.snapshot()
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await close(s)

    asyncio.run(run())


def test_snapshot_budget_exact_envelope_boundary_is_inclusive(tmp_path):
    async def run():
        s = await setup(tmp_path, pending=False)
        try:
            assert (await s.owner.reconcile()).ready
            exact_bytes = len(s.owner._snapshot)
            for limit in (exact_bytes, exact_bytes - 1):
                s.owner.invalidate()
                s.owner = s.state.owner = SessionCalibrationOwner(
                    **{**s.owner_args, "snapshot_bytes": limit}
                )
                result = await s.owner.reconcile()
                if limit == exact_bytes:
                    assert result.ready and len(s.owner._snapshot) == exact_bytes
                    assert s.owner.snapshot()["notices"] == []
                else:
                    assert not result.ready and result.reason == "snapshot_capacity"
                    assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("field", ["_window", "_index", "_identity"])
def test_swapped_owner_references_cleanup_original_proof_not_replacement(
    tmp_path, field
):
    async def run():
        s = await setup(tmp_path)
        replacement_window = LiveEventWindow()
        replacement_window.open()
        replacement_proof = replacement_window.seal_session(
            replacement_window.begin_session(s.native)
        )
        try:
            assert (await s.owner.reconcile()).ready
            original_proof = s.owner._proof
            assert s.window.is_sealed(original_proof)
            replacement = (
                replacement_window
                if field == "_window"
                else copy.copy(getattr(s.owner, field))
            )
            setattr(s.owner, field, replacement)
            with pytest.raises(OpenCodeCalibrationChanged):
                s.owner.snapshot()
            assert not s.window.is_sealed(original_proof)
            assert s.native in s.window.dirty_sessions
            assert replacement_window.is_sealed(replacement_proof)
            assert s.native not in replacement_window.dirty_sessions
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "field", ["runtime", "runtimeId", "sessionId", "sourceNamespace"]
)
def test_complete_child_snapshot_must_keep_all_four_original_scope_fields(
    tmp_path, monkeypatch, field
):
    async def run():
        s = await setup(tmp_path)
        actual_snapshot = s.owner._notices.snapshot

        def changed_scope():
            value = actual_snapshot()
            value["scope"][field] = "different-value"
            return value

        monkeypatch.setattr(s.owner._notices, "snapshot", changed_scope)
        try:
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.owner.reconcile()
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


def test_notice_pending_count_must_equal_complete_snapshot_set(tmp_path, monkeypatch):
    async def run():
        s = await setup(tmp_path)
        actual_snapshot = s.owner._notices.snapshot

        def missing_pending():
            value = actual_snapshot()
            value["notices"].pop()
            return value

        monkeypatch.setattr(s.owner._notices, "snapshot", missing_pending)
        try:
            result = await s.owner.reconcile()
            assert not result.ready and result.reason == "pending_mismatch"
            assert result.notice_snapshot_ready
            assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["copied", "cancel_after_notice", "invalidate_after_notice"]
)
def test_last_notice_return_and_proof_original_identity_are_still_fenced(
    tmp_path, monkeypatch, kind
):
    async def run():
        s = await setup(tmp_path)
        if kind != "copied":
            actual_reconcile = s.owner._notices.reconcile

            async def changed_return(**kwargs):
                result = await actual_reconcile(**kwargs)
                if kind == "cancel_after_notice":
                    raise asyncio.CancelledError()
                s.owner.invalidate()
                return result

            monkeypatch.setattr(s.owner._notices, "reconcile", changed_return)
        try:
            if kind == "copied":
                assert (await s.owner.reconcile()).ready
                original = s.owner._proof
                s.owner._proof = replace(original)
                with pytest.raises(OpenCodeCalibrationChanged):
                    s.owner.snapshot()
                # A copied capability may not revoke a registered original.
                assert s.window.is_sealed(original)
            else:
                expected = (
                    asyncio.CancelledError
                    if kind == "cancel_after_notice"
                    else OpenCodeCalibrationChanged
                )
                with pytest.raises(expected):
                    await s.owner.reconcile()
                assert_unready(s)
        finally:
            await close(s)

    asyncio.run(run())


def test_overall_ready_requires_real_missing_message_hides_to_be_acknowledged(tmp_path):
    async def run():
        s = await setup(tmp_path)
        try:
            assert (await s.owner.reconcile()).ready
            before = len(s.strict_sent)
            removed_ids = {
                item["id"]
                for notification in s.strict_sent[-1]
                for item in notification["params"]["items"]
            }
            # Native msg_two disappeared after a previous accepted projection.
            s.state.history = [page(message())] * 4
            result = await s.owner.reconcile()
            assert result.ready and result.history_read_complete
            hidden = [
                item
                for batch in s.strict_sent[before:]
                if batch[0]["method"] != METHODS[0]
                for notification in batch
                for item in notification["params"]["items"]
                if item["id"] in removed_ids
                and item["content"].get(PROJECTION_CONTENT_KEY, {}).get("hidden")
            ]
            assert len(hidden) == 2
            assert {item["id"] for item in hidden} == removed_ids
            assert all(item["content"]["text"] == "" for item in hidden)
            assert s.owner.snapshot()["complete"]
            assert s.native not in s.window.dirty_sessions
        finally:
            await close(s)

    asyncio.run(run())
