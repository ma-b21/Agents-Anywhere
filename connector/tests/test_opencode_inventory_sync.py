from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_opencode_client import fixture
from test_opencode_identity import TARGET, MemoryKV, admitted

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.errors import RuntimeProtocolError
from connector.runtime_protocol.ingest_receipt import IngestUnitReceipt
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.instance_models import RuntimeSourceKey
from connector.runtimes.opencode import inventory_sync
from connector.runtimes.opencode.checkpoints import CHECKPOINT_KEY
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.identity import SOURCE_IDENTITY_KEY
from connector.runtimes.opencode.inventory_sync import (
    InventoryLimits,
    InventoryReconciler,
    OpenCodeInventoryCapacity,
)
from connector.runtimes.opencode.sessions import parse_native_session
from connector.runtimes.opencode.window import LiveEventWindow
from connector.server.runtime_host import ConnectorRuntimeHost

BEGIN = "session.inventory.begin"
META = "session.meta.upsert"
SOURCE = "session.source.updated"
COMPLETE = "session.inventory.complete"
SECRET = "synthetic-inventory-private-value"


def native(native_id="ses_inventory_one", **extra):
    value = copy.deepcopy(fixture("session.failed")["response"]["json"]["data"])
    value["id"] = native_id
    value.update(extra)
    return value


def page(*rows, next_cursor=None):
    return {"data": list(rows), "cursor": {"next": next_cursor}}


def request_bytes(notifications):
    return len(
        json.dumps(
            {"notifications": notifications},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


async def setup(*, pages=None, limits=None, kv=None):
    kv = kv if kv is not None else MemoryKV()
    kv.set("unrelated", {"must": "survive"})
    identity, source, _ = await admitted(kv)
    state = SimpleNamespace(hook=None, reject=None, reply=None, error=None)
    reads, sent, events = [], [], []
    pages = pages if pages is not None else {None: page(native())}

    async def event(value):
        events.append(value)
        if state.hook:
            await state.hook(value)

    async def handle(request):
        assert request.method == "GET" and not await request.aread()
        assert request.url.path == "/api/session", "Inventory must not fetch history"
        params = dict(request.url.params)
        cursor = params.get("cursor")
        assert params == (
            {"limit": str(sync._limits.page_size), "order": "desc"}
            if cursor is None
            else {"limit": str(sync._limits.page_size), "cursor": cursor}
        ), "Inventory must include archived and child sessions without filters"
        reads.append(cursor)
        await event(("read", cursor))
        value = pages[cursor]
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, int):
            return httpx.Response(value, json={"private": SECRET})
        return httpx.Response(200, json=value)

    client = OpenCodeClient(
        OpenCodeEndpoint(TARGET.connection_generation[2]),
        transport=httpx.MockTransport(handle),
    )

    async def strict(notifications):
        assert len(notifications) in (1, 2)
        methods = tuple(row["method"] for row in notifications)
        assert methods in ((BEGIN,), (META, SOURCE), (COMPLETE,))
        assert all(
            row["params"]["runtime"] == "opencode"
            and row["params"]["runtimeId"] == "rti_inventory"
            for row in notifications
        )
        assert request_bytes(notifications) <= sync._limits.max_request_bytes
        sent.append(copy.deepcopy(notifications))
        await event(("strict", methods[0]))
        if state.error and state.error[0] == methods[0]:
            raise state.error[1]
        if state.reply and state.reply[0] == methods[0]:
            return copy.deepcopy(state.reply[1])
        rejection = (
            state.reject if state.reject and state.reject[0] == methods[0] else None
        )
        index = rejection[1] if rejection else None
        return {
            "accepted": len(notifications) - (index is not None),
            "rejected": (
                [{"index": index, "method": methods[index], "code": "unavailable"}]
                if index is not None
                else []
            ),
        }

    notifier, fallback = AsyncMock(), AsyncMock()
    base = ConnectorRuntimeHost(
        "conn_inventory",
        notifier,
        AsyncMock(),
        ingest_notifications=fallback,
        strict_ingest_notifications=strict,
    )
    base._runtime_kv = kv
    host = RuntimeInstanceHost(
        base, RuntimeInstanceSpec("rti_inventory", "opencode", "Inventory")
    )
    window = LiveEventWindow()
    window.open()
    inventory_lock, publication_lock = asyncio.Lock(), asyncio.Lock()
    args = {
        "client": client,
        "host": host,
        "identity": identity,
        "source": source,
        "window": window,
        "runtime_id": "rti_inventory",
        "inventory_lock": inventory_lock,
        "publication_lock": publication_lock,
    }
    if limits is not None:
        args["limits"] = limits
    sync = InventoryReconciler(**args)
    return SimpleNamespace(
        kv=kv,
        identity=identity,
        source=source,
        state=state,
        reads=reads,
        sent=sent,
        events=events,
        pages=pages,
        client=client,
        host=host,
        window=window,
        sync=sync,
        args=args,
        inventory_lock=inventory_lock,
        publication_lock=publication_lock,
        notifier=notifier,
        fallback=fallback,
    )


def methods(s):
    return [batch[0]["method"] for batch in s.sent]


def assert_unacked(s):
    assert s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"] is False
    assert s.window.runtime_dirty
    assert s.kv.get("unrelated") == {"must": "survive"}
    assert s.kv.get(CHECKPOINT_KEY) is None
    s.notifier.assert_not_called()
    s.fallback.assert_not_called()


def change(s, kind):
    if kind == "local":
        s.window.append({"type": "session.updated", "data": {}}, session_id="ses_else")
    elif kind == "global":
        s.window.append({"type": "global.changed", "data": {}}, session_id=None)
    elif kind == "disconnect":
        s.window.close()
    elif kind == "reopen":
        s.window.close()
        s.window.open()
    elif kind == "source":
        s.identity.fence()
    elif kind == "invalidate":
        s.sync.invalidate()
    else:
        raise AssertionError(kind)


async def spin_until(predicate):
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate(), "Inventory did not reach expected event-loop state"


def test_real_rest_host_empty_inventory_ack_does_not_claim_runtime_ready():
    async def run():
        s = await setup(pages={None: page()})
        try:
            dirty = s.window.begin_session("ses_unrelated_dirty")
            result = await s.sync.reconcile()
            assert result.observed_sessions == result.acknowledged_sessions == 0
            assert result.complete_acknowledged
            assert result.references == ()
            assert methods(s) == [BEGIN, COMPLETE] and s.reads == [None]
            begin = s.sent[0][0]["params"]
            complete = s.sent[-1][0]["params"]
            assert len(begin["scanToken"]) == 64
            assert complete["scanToken"] == begin["scanToken"]
            assert complete["sessions"] == [] and complete["complete"] is True
            assert s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"] is True
            assert s.window.is_current(result.ticket)
            assert s.window.is_current(dirty)
            assert s.window.dirty_sessions == ("ses_unrelated_dirty",)
            assert s.window.runtime_dirty
            assert s.kv.get(CHECKPOINT_KEY) is None
            s.notifier.assert_not_called()
            s.fallback.assert_not_called()
        finally:
            await s.client.aclose()

    asyncio.run(run())


def test_multpage_all_types_archived_zero_children_preserved_without_extra_reads(
    tmp_path,
):
    async def run():
        first = native(type="background", password=SECRET, metadata={"hidden": SECRET})
        second = native("ses_child", type="nonchat", parentID=first["id"])
        second["time"]["archived"] = 0
        s = await setup(
            pages={None: page(first, next_cursor="next-one"), "next-one": page(second)},
            kv=JsonKeyValueStore(tmp_path / "库存.json"),
        )
        try:
            result = await s.sync.reconcile()
            assert result.observed_sessions == result.acknowledged_sessions == 2
            assert result.complete_acknowledged and s.window.is_current(result.ticket)
            assert result.references == tuple(
                (
                    value["id"],
                    s.identity.session_id(s.source, value["id"]),
                    parse_native_session(value).revision,
                )
                for value in (first, second)
            )
            assert s.reads == [None, "next-one"]
            assert methods(s) == [BEGIN, META, META, COMPLETE]
            entries = s.sent[-1][0]["params"]["sessions"]
            assert [entry["externalSessionId"] for entry in entries] == [
                first["id"],
                second["id"],
            ]
            assert [entry["sourceState"] for entry in entries] == [
                "available",
                "archived",
            ]
            for row, value in zip(s.sent[1:3], (first, second), strict=True):
                assert row[0]["params"]["sessionId"] == s.identity.session_id(
                    s.source, value["id"]
                )
                assert row[0]["params"]["title"] == value["title"]
                assert row[1]["params"]["observationOrigin"] == "inventory"
            child = s.sent[2][0]["params"]["metadata"]
            assert (
                child["nativeParentId"] == first["id"]
                and child["nativeArchivedAt"] == 0
            )
            assert SECRET not in json.dumps(s.sent, ensure_ascii=False)
            assert len(s.kv.get(SOURCE_IDENTITY_KEY)["anchors"]) == 2
            assert s.kv.get(CHECKPOINT_KEY) is None
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("cursor", [{}, {"next": None}, {"previous": "old"}])
def test_all_legal_terminal_cursor_forms_are_complete(cursor):
    async def run():
        s = await setup(pages={None: {"data": [], "cursor": cursor}})
        try:
            assert (await s.sync.reconcile()).complete_acknowledged
            assert methods(s) == [BEGIN, COMPLETE]
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        {"data": []},
        {"data": [], "cursor": None},
        {"data": {}, "cursor": {}},
        {"data": [], "cursor": {"nexxt": None}},
        {"data": [], "cursor": {"next": ""}},
        {"data": [], "cursor": {"next": True}},
        {"data": [], "cursor": {}, "extra": True},
        page({"id": "ses_invalid", "time": {}}),
        page(native("ses非法路由")),
        401,
        500,
    ],
)
def test_bad_tail_never_completes_or_discards_prior_accepted_metadata(bad):
    async def run():
        s = await setup(pages={None: page(native(), next_cursor="tail"), "tail": bad})
        try:
            with pytest.raises(RuntimeProtocolError) as caught:
                await s.sync.reconcile()
            assert SECRET not in str(caught.value)
            assert methods(s) == [BEGIN, META]
            assert len(s.kv.get(SOURCE_IDENTITY_KEY)["anchors"]) == 1
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("duplicate", ["same-page", "next-page", "cursor"])
def test_duplicate_session_or_cursor_is_not_a_complete_inventory(duplicate):
    async def run():
        value = native()
        pages = (
            {None: page(value, value)}
            if duplicate == "same-page"
            else {
                None: page(value, next_cursor="tail"),
                "tail": page(value)
                if duplicate == "next-page"
                else page(next_cursor="tail"),
            }
        )
        s = await setup(pages=pages)
        try:
            with pytest.raises(RuntimeProtocolError):
                await s.sync.reconcile()
            assert COMPLETE not in methods(s)
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "method,index", [(BEGIN, 0), (META, 0), (META, 1), (COMPLETE, 0)]
)
def test_partial_rejection_preserves_only_accepted_meta_anchor(method, index):
    async def run():
        s = await setup()
        s.state.reject = (method, index)
        try:
            with pytest.raises(RuntimeProtocolError):
                await s.sync.reconcile()
            assert bool(s.kv.get(SOURCE_IDENTITY_KEY)["anchors"]) == (
                method == COMPLETE or (method == META and index == 1)
            )
            assert methods(s) == (
                [BEGIN]
                if method == BEGIN
                else [BEGIN, META]
                if method == META
                else [BEGIN, META, COMPLETE]
            )
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("method", [BEGIN, META, COMPLETE])
@pytest.mark.parametrize(
    "reply",
    [
        None,
        {},
        {"accepted": True, "rejected": []},
        {"accepted": 999, "rejected": []},
        {"accepted": 0, "rejected": []},
        {"accepted": 0, "rejected": [{"index": 0, "method": "wrong", "code": "x"}]},
    ],
)
def test_malformed_strict_receipt_never_checkpoints_inventory(method, reply):
    async def run():
        s = await setup()
        s.state.reply = (method, reply)
        try:
            with pytest.raises(RuntimeProtocolError) as caught:
                await s.sync.reconcile()
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert_unacked(s)
            if method != COMPLETE:
                assert COMPLETE not in methods(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("method", [BEGIN, META, COMPLETE])
def test_unexpected_host_exception_is_sanitized_without_private_chain(method):
    async def run():
        s = await setup()
        s.state.error = (method, RuntimeError(SECRET))
        try:
            with pytest.raises(RuntimeProtocolError) as caught:
                await s.sync.reconcile()
            assert SECRET not in str(caught.value)
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "stage", [("strict", BEGIN), ("read", None), ("strict", META), ("strict", COMPLETE)]
)
@pytest.mark.parametrize(
    "kind", ["local", "global", "disconnect", "reopen", "source", "invalidate"]
)
def test_each_host_and_native_await_rechecks_original_window_and_scope(stage, kind):
    async def run():
        s = await setup()

        async def hook(value):
            if value == stage:
                change(s, kind)

        s.state.hook = hook
        try:
            with pytest.raises(RuntimeProtocolError):
                await s.sync.reconcile()
            assert_unacked(s)
            if stage != ("strict", COMPLETE):
                assert COMPLETE not in methods(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "stage", [("strict", BEGIN), ("read", None), ("strict", META), ("strict", COMPLETE)]
)
def test_cancellation_at_every_external_await_releases_locks_and_original_ticket(stage):
    async def run():
        s = await setup()
        entered = asyncio.Event()

        async def hook(value):
            if value == stage:
                entered.set()
                await asyncio.Event().wait()

        s.state.hook = hook
        task = asyncio.create_task(s.sync.reconcile())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not s.inventory_lock.locked() and not s.publication_lock.locked()
            assert s.window._inventory_ticket is None
            assert_unacked(s)
            s.state.hook = None
            assert (await s.sync.reconcile()).complete_acknowledged
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["local", "global", "disconnect", "source", "invalidate"]
)
def test_complete_ack_waiting_for_identity_lock_does_not_persist_stale_inventory(kind):
    async def run():
        s = await setup(pages={None: page()})
        entered = asyncio.Event()

        async def hook(value):
            if value == ("strict", COMPLETE):
                entered.set()

        s.state.hook = hook
        await s.identity._lock.acquire()
        task = asyncio.create_task(s.sync.reconcile())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await spin_until(lambda: bool(s.identity._lock._waiters))
            before = s.kv.get(SOURCE_IDENTITY_KEY)
            change(s, kind)
            s.identity._lock.release()
            with pytest.raises(RuntimeProtocolError):
                await task
            assert s.kv.get(SOURCE_IDENTITY_KEY) == before
            assert_unacked(s)
        finally:
            if s.identity._lock.locked():
                s.identity._lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


def test_shared_inventory_lock_and_busy_object_reject_without_queue_or_second_begin():
    async def run():
        s = await setup()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hook(value):
            if value == ("strict", BEGIN):
                entered.set()
                await release.wait()

        s.state.hook = hook
        other = InventoryReconciler(**s.args)
        task = asyncio.create_task(s.sync.reconcile())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            current = s.window._inventory_ticket
            for coordinator in (s.sync, other):
                with pytest.raises(OpenCodeInventoryCapacity):
                    await coordinator.reconcile()
                assert s.window.is_current(current)
                assert methods(s) == [BEGIN]
            release.set()
            assert (await task).complete_acknowledged
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


def test_waiting_publication_lock_is_fenced_before_begin_and_cancellation_releases_inventory():
    async def run():
        s = await setup()
        await s.publication_lock.acquire()
        task = asyncio.create_task(s.sync.reconcile())
        try:
            await spin_until(lambda: bool(s.publication_lock._waiters))
            assert not s.sent and not s.reads
            change(s, "local")
            s.publication_lock.release()
            with pytest.raises(RuntimeProtocolError):
                await task
            assert not s.sent and not s.reads
            assert not s.inventory_lock.locked()
            assert_unacked(s)
        finally:
            if s.publication_lock.locked():
                s.publication_lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["invalidate", "cancel", "failure"])
def test_stale_attempt_cleanup_cannot_revoke_replacement_inventory_ticket(mode):
    async def run():
        s = await setup()
        replacement = None

        async def hook(value):
            nonlocal replacement
            if value == ("strict", BEGIN):
                replacement = s.window.begin_inventory()
                if mode == "invalidate":
                    s.sync.invalidate()
                elif mode == "cancel":
                    raise asyncio.CancelledError()
                else:
                    raise RuntimeError(SECRET)

        s.state.hook = hook
        try:
            with pytest.raises(
                asyncio.CancelledError if mode == "cancel" else RuntimeProtocolError
            ):
                await s.sync.reconcile()
            assert s.window.is_current(replacement)
            assert methods(s) == [BEGIN]
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field",
    [
        "client",
        "host",
        "identity",
        "source",
        "window",
        "endpoint",
        "client_limits",
        "inventory_lock",
        "publication_lock",
        "limits",
    ],
)
def test_equal_replacement_objects_and_locks_do_not_rebind_runtime(field):
    async def run():
        s = await setup()
        if field in {"endpoint", "client_limits"}:
            attr = "_endpoint" if field == "endpoint" else "limits"
            setattr(s.client, attr, replace(getattr(s.client, attr)))
        elif field == "limits":
            s.sync._limits = replace(s.sync._limits)
        elif field in {"inventory_lock", "publication_lock"}:
            setattr(s.sync, "_" + field, asyncio.Lock())
        else:
            value = getattr(s.sync, "_" + field)
            setattr(s.sync, "_" + field, copy.copy(value))
        try:
            with pytest.raises(RuntimeProtocolError):
                await s.sync.reconcile()
            assert not s.sent and not s.reads
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["before", "read", "complete"])
@pytest.mark.parametrize(
    "field", ["connector_id", "runtime_type", "runtime_id", "source_key"]
)
def test_host_scope_changes_are_rejected_before_next_publication(stage, field):
    async def run():
        s = await setup()

        def mutate():
            if field == "connector_id":
                s.host.base._connector_id = "conn_other"
            elif field in {"runtime_type", "runtime_id"}:
                object.__setattr__(s.host.instance, field, "other")
            else:
                object.__setattr__(
                    s.host, "source_key", RuntimeSourceKey("test", "other-source")
                )

        async def hook(value):
            if value == (("read", None) if stage == "read" else ("strict", COMPLETE)):
                mutate()

        if stage == "before":
            mutate()
        else:
            s.state.hook = hook
        try:
            with pytest.raises(RuntimeProtocolError):
                await s.sync.reconcile()
            assert_unacked(s)
            if stage != "complete":
                assert COMPLETE not in methods(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [
        ("page_size", 0),
        ("page_size", 101),
        ("max_pages", 0),
        ("max_pages", 1001),
        ("max_sessions", 0),
        ("max_sessions", 1025),
        ("max_request_bytes", 0),
        ("max_request_bytes", 512 * 1024 + 1),
        ("max_pages", True),
    ],
)
def test_inventory_limits_are_positive_nonboolean_and_cannot_exceed_ceiling(
    field, value
):
    with pytest.raises((TypeError, ValueError)):
        InventoryLimits(**{field: value})


@pytest.mark.parametrize("kind", ["single-page", "sessions", "pages", "complete-bytes"])
def test_independent_inventory_capacity_never_sends_complete_true(kind):
    async def run():
        if kind == "single-page":
            limits = InventoryLimits(page_size=1)
            pages = {None: page(native(), native("ses_two"))}
        elif kind == "sessions":
            limits = InventoryLimits(max_sessions=1)
            pages = {
                None: page(native(), next_cursor="tail"),
                "tail": page(native("ses_two")),
            }
        elif kind == "pages":
            limits = InventoryLimits(max_pages=1)
            pages = {None: page(next_cursor="tail"), "tail": page()}
        else:
            limits = InventoryLimits(max_request_bytes=300)
            pages = {None: page(native())}
        s = await setup(limits=limits, pages=pages)
        try:
            with pytest.raises(OpenCodeInventoryCapacity):
                await s.sync.reconcile()
            assert COMPLETE not in methods(s)
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["empty-complete", "row-utf8"])
def test_request_budget_counts_entire_utf8_envelope_exactly_without_truncation(kind):
    async def run():
        value = native(
            title="很长的标题：" * 200,
            location={"directory": "D:/项目/" + "资料" * 100},
        )
        pages = {None: page()} if kind == "empty-complete" else {None: page(value)}
        baseline = await setup(pages=pages)
        try:
            await baseline.sync.reconcile()
            exact = max(request_bytes(batch) for batch in baseline.sent)
        finally:
            await baseline.client.aclose()
        for delta in (0, -1):
            s = await setup(
                pages=pages, limits=InventoryLimits(max_request_bytes=exact + delta)
            )
            try:
                if delta == 0:
                    assert (await s.sync.reconcile()).complete_acknowledged
                    if kind == "row-utf8":
                        assert s.sent[1][0]["params"]["title"] == value["title"]
                else:
                    with pytest.raises(OpenCodeInventoryCapacity):
                        await s.sync.reconcile()
                    assert COMPLETE not in methods(s)
                    assert_unacked(s)
            finally:
                await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize("method", ["reconcile", "invalidate"])
def test_foreign_loop_control_is_zero_mutation_even_during_active_scan(busy, method):
    async def run():
        s = await setup()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hook(value):
            if value == ("strict", BEGIN):
                entered.set()
                await release.wait()

        s.state.hook = hook
        task = asyncio.create_task(s.sync.reconcile()) if busy else None
        try:
            if task:
                await asyncio.wait_for(entered.wait(), 2)
            ticket = s.window._inventory_ticket
            before = copy.deepcopy(
                (s.kv.get(SOURCE_IDENTITY_KEY), s.events, s.reads, s.sent)
            )

            def foreign():
                async def call():
                    with pytest.raises((ValueError, RuntimeProtocolError)):
                        if method == "reconcile":
                            await s.sync.reconcile()
                        else:
                            s.sync.invalidate()

                asyncio.run(call())

            await asyncio.to_thread(foreign)
            assert (s.kv.get(SOURCE_IDENTITY_KEY), s.events, s.reads, s.sent) == before
            assert s.window._inventory_ticket is ticket
            release.set()
            if task:
                assert (await task).complete_acknowledged
            else:
                s.state.hook = None
                assert (await s.sync.reconcile()).complete_acknowledged
        finally:
            release.set()
            if task and not task.done():
                task.cancel()
            if task:
                await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


def test_successful_ticket_is_revoked_by_invalidate_and_new_scan_replaces_old_result():
    async def run():
        s = await setup(pages={None: page()})
        try:
            first = await s.sync.reconcile()
            before = s.kv.get(SOURCE_IDENTITY_KEY)
            assert s.window.is_current(first.ticket)
            s.sync.invalidate()
            assert not s.window.is_current(first.ticket)
            assert not s.window.mark_inventory_reconciled(first.ticket)
            assert s.kv.get(SOURCE_IDENTITY_KEY) == before
            second = await s.sync.reconcile()
            third = await s.sync.reconcile()
            assert not s.window.is_current(first.ticket)
            assert not s.window.is_current(second.ticket)
            assert s.window.is_current(third.ticket)
            tokens = [
                batch[0]["params"]["scanToken"]
                for batch in s.sent
                if batch[0]["method"] == BEGIN
            ]
            assert len(set(tokens)) == 3
            s.sync.invalidate()
            assert not s.window.is_current(third.ticket)
            assert s.window.runtime_dirty
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["cancel", "local", "source", "invalidate"])
def test_waiting_identity_anchor_lock_retains_only_legitimate_accepted_meta_fact(kind):
    async def run():
        s = await setup()
        entered = asyncio.Event()

        async def hook(value):
            if value == ("strict", META):
                await s.identity._lock.acquire()
                entered.set()

        s.state.hook = hook
        task = asyncio.create_task(s.sync.reconcile())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await spin_until(lambda: bool(s.identity._lock._waiters))
            if kind == "cancel":
                task.cancel()
            else:
                change(s, kind)
            s.identity._lock.release()
            with pytest.raises(
                asyncio.CancelledError if kind == "cancel" else RuntimeProtocolError
            ):
                await task
            assert bool(s.kv.get(SOURCE_IDENTITY_KEY)["anchors"]) == (
                kind in {"local", "invalidate"}
            )
            assert methods(s) == [BEGIN, META]
            assert not s.inventory_lock.locked() and not s.publication_lock.locked()
            assert_unacked(s)
        finally:
            if s.identity._lock.locked():
                s.identity._lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["cancel", "invalidate"])
def test_final_row_fairness_yield_cannot_continue_to_complete_after_revocation(
    monkeypatch, kind
):
    async def run():
        s = await setup()
        entered, release = asyncio.Event(), asyncio.Event()
        original_sleep = asyncio.sleep
        task = None

        async def guarded_sleep(delay):
            if asyncio.current_task() is task:
                assert delay == 0
                entered.set()
                await release.wait()
            else:
                await original_sleep(delay)

        monkeypatch.setattr(inventory_sync.asyncio, "sleep", guarded_sleep)
        task = asyncio.create_task(s.sync.reconcile())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert methods(s) == [BEGIN, META]
            assert len(s.kv.get(SOURCE_IDENTITY_KEY)["anchors"]) == 1
            if kind == "cancel":
                task.cancel()
            else:
                s.sync.invalidate()
                release.set()
            with pytest.raises(
                asyncio.CancelledError if kind == "cancel" else RuntimeProtocolError
            ):
                await task
            assert methods(s) == [BEGIN, META]
            assert_unacked(s)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


def test_cancellation_waiting_for_inventory_marker_lock_never_persists_ack():
    async def run():
        s = await setup(pages={None: page()})
        entered = asyncio.Event()

        async def hook(value):
            if value == ("strict", COMPLETE):
                entered.set()

        s.state.hook = hook
        await s.identity._lock.acquire()
        task = asyncio.create_task(s.sync.reconcile())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await spin_until(lambda: bool(s.identity._lock._waiters))
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert s.window._inventory_ticket is None
            assert not s.inventory_lock.locked() and not s.publication_lock.locked()
            assert_unacked(s)
        finally:
            s.identity._lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "list",
        "count",
        "index",
        "method",
        "accepted-type",
        "accepted-code",
        "rejected-missing",
        "rejected-private",
        "untyped",
    ],
)
def test_local_typed_receipt_validator_refuses_forged_rows_before_any_anchor(
    monkeypatch, kind
):
    original = RuntimeInstanceHost.publish_runtime_notifications_strict

    async def patched(host, runtime, notifications, *, runtime_id=None):
        receipts = await original(host, runtime, notifications, runtime_id=runtime_id)
        if notifications[0]["method"] != META:
            return receipts
        good = receipts[0]
        if kind == "list":
            return list(receipts)
        if kind == "count":
            return receipts[:1]
        bad = {
            "index": replace(good, index=True),
            "method": replace(good, method=SOURCE),
            "accepted-type": replace(good, accepted=1),
            "accepted-code": replace(good, rejection_code="invalid"),
            "rejected-missing": IngestUnitReceipt(0, META, False, None),
            "rejected-private": IngestUnitReceipt(0, META, False, SECRET + " private"),
            "untyped": SimpleNamespace(
                index=0, method=META, accepted=True, rejection_code=None
            ),
        }[kind]
        return (bad, receipts[1])

    monkeypatch.setattr(
        RuntimeInstanceHost, "publish_runtime_notifications_strict", patched
    )

    async def run():
        s = await setup()
        try:
            with pytest.raises(RuntimeProtocolError) as caught:
                await s.sync.reconcile()
            assert SECRET not in str(caught.value)
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert s.kv.get(SOURCE_IDENTITY_KEY)["anchors"] == []
            assert methods(s) == [BEGIN, META]
            assert_unacked(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


def test_complete_entry_bytes_accumulate_across_rows_and_limit_is_not_per_entry():
    async def run():
        rows = [native(f"ses_many_{i}") for i in range(30)]
        baseline = await setup(pages={None: page(*rows)})
        try:
            await baseline.sync.reconcile()
            exact = request_bytes(baseline.sent[-1])
            assert all(request_bytes(batch) < exact for batch in baseline.sent[:-1])
        finally:
            await baseline.client.aclose()
        for delta in (0, -1):
            s = await setup(
                pages={None: page(*rows)},
                limits=InventoryLimits(max_request_bytes=exact + delta),
            )
            try:
                if delta == 0:
                    result = await s.sync.reconcile()
                    assert (
                        result.observed_sessions == result.acknowledged_sessions == 30
                    )
                    assert len(s.sent[-1][0]["params"]["sessions"]) == 30
                else:
                    with pytest.raises(OpenCodeInventoryCapacity):
                        await s.sync.reconcile()
                    assert COMPLETE not in methods(s)
                    assert len(s.sent) > 2
                    assert len(s.kv.get(SOURCE_IDENTITY_KEY)["anchors"]) == 8
                    assert_unacked(s)
            finally:
                await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["anchor", "marker"])
def test_identity_storage_failure_after_host_ack_never_reports_complete(stage):
    async def run():
        s = await setup()

        async def hook(value):
            if value == ("strict", META if stage == "anchor" else COMPLETE):
                s.kv.set_error = True

        s.state.hook = hook
        try:
            with pytest.raises(RuntimeProtocolError) as caught:
                await s.sync.reconcile()
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert "synthetic-secret" not in str(caught.value)
            assert s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"] is False
            assert s.window._inventory_ticket is None and s.window.runtime_dirty
            if stage == "anchor":
                assert COMPLETE not in methods(s)
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("guard_kind", ["not-callable", "bool", "coroutine", "fence"])
def test_identity_inventory_guard_is_sync_and_runs_before_persist(guard_kind):
    async def run():
        s = await setup(pages={None: page()})
        before = s.kv.get(SOURCE_IDENTITY_KEY)
        body_ran = False

        async def coroutine():
            nonlocal body_ran
            body_ran = True

        guard = {
            "not-callable": True,
            "bool": lambda: True,
            "coroutine": coroutine,
            "fence": s.identity.fence,
        }[guard_kind]
        try:
            with pytest.raises((TypeError, RuntimeProtocolError)):
                await s.identity.record_inventory_acked(s.source, guard=guard)
            assert not body_ran
            assert s.kv.get(SOURCE_IDENTITY_KEY) == before
        finally:
            await s.client.aclose()

    asyncio.run(run())


def test_original_inventory_ticket_cas_does_not_modify_session_proof_or_replacement():
    window = LiveEventWindow()
    window.open()
    proof = window.seal_session(window.begin_session("ses_clean"))
    dirty = window.begin_session("ses_dirty")
    old = window.begin_inventory()
    current = window.begin_inventory()
    before = (
        window.epoch,
        window.dirty_sessions,
        window.clean_proof_count,
        window.ticket_count,
    )
    assert not window.invalidate_inventory(old)
    assert not window.invalidate_inventory(replace(current))
    assert not window.invalidate_inventory(dirty)
    assert not window.invalidate_inventory(None)
    assert window.is_current(current)
    assert window.invalidate_inventory(current)
    assert not window.is_current(current)
    assert window.is_sealed(proof) and window.is_current(dirty)
    assert (
        window.epoch,
        window.dirty_sessions,
        window.clean_proof_count,
        window.ticket_count,
    ) == before
    assert window.runtime_dirty


def test_complete_references_are_minimal_immutable_and_detached_from_native_rows():
    async def run():
        row = native(title="private-reference-title", password=SECRET)
        row["location"]["directory"] = "D:/private-reference-cwd"
        row["metadata"] = {"private": SECRET}
        s = await setup(pages={None: page(row)})
        try:
            result = await s.sync.reconcile()
            expected = (
                row["id"],
                s.identity.session_id(s.source, row["id"]),
                parse_native_session(row).revision,
            )
            assert result.references == (expected,)
            assert (
                type(result.references) is tuple and type(result.references[0]) is tuple
            )
            assert all(type(value) is str for value in result.references[0])
            assert len(expected[2]) == 64
            assert set(expected[2]) <= set("0123456789abcdef")
            serialized = json.dumps(result.references, ensure_ascii=False)
            assert "private-reference" not in serialized and SECRET not in serialized
            assert s.reads == [None]
            assert methods(s) == [BEGIN, META, COMPLETE]
            row["id"] = "ses_after_return"
            row["title"] = "changed"
            row["location"]["directory"] = "changed"
            row["time"]["updated"] += 1
            assert result.references == (expected,)
            with pytest.raises(TypeError):
                result.references[0][0] = "ses_forged"
            with pytest.raises(AttributeError):
                result.references = ()
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "changed", ["updated", "title", "cwd", "agent", "archive", "unused"]
)
def test_repeated_inventory_references_version_projected_facts_not_raw_metadata(
    changed,
):
    async def run():
        original = native()
        s = await setup(pages={None: page(original)})
        try:
            first = await s.sync.reconcile()
            first_reference = first.references
            altered = copy.deepcopy(original)
            if changed == "updated":
                altered["time"]["updated"] += 1
            elif changed == "title":
                altered["title"] = "changed title"
            elif changed == "cwd":
                altered["location"]["directory"] = "D:/changed-folder"
            elif changed == "agent":
                altered["agent"] = "changed-agent"
            elif changed == "archive":
                altered["time"]["archived"] = 0
            else:
                altered["password"] = SECRET
                altered["metadata"] = {"private": SECRET}
            s.pages[None] = page(altered)
            second = await s.sync.reconcile()
            assert not s.window.is_current(first.ticket)
            assert s.window.is_current(second.ticket)
            assert first.references == first_reference
            assert first.references[0][:2] == second.references[0][:2]
            assert (first.references[0][2] == second.references[0][2]) is (
                changed == "unused"
            )
            assert second.references[0][2] == parse_native_session(altered).revision
            assert s.reads == [None, None]
        finally:
            await s.client.aclose()

    asyncio.run(run())


def test_references_do_not_escape_after_complete_ack_before_identity_marker():
    async def run():
        s = await setup()
        reached = asyncio.Event()
        delivered = []

        async def hook(value):
            if value == ("strict", COMPLETE):
                await s.identity._lock.acquire()
                reached.set()

        async def scan():
            delivered.append(await s.sync.reconcile())

        task = None
        try:
            s.state.hook = hook
            task = asyncio.create_task(scan())
            await asyncio.wait_for(reached.wait(), 5)
            await asyncio.sleep(0)
            assert not task.done() and delivered == []
            assert methods(s) == [BEGIN, META, COMPLETE]
            assert s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"] is False
            s.identity._lock.release()
            await task
            assert len(delivered) == 1 and len(delivered[0].references) == 1
            assert delivered[0].complete_acknowledged
            assert s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"] is True
        finally:
            if s.identity._lock.locked():
                s.identity._lock.release()
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", ["tail", "meta", "source", "complete", "marker", "cancel"]
)
def test_failed_inventory_never_returns_partial_reference_authority(failure):
    async def run():
        s = await setup(
            pages={
                None: page(native(), next_cursor="tail"),
                "tail": page(native("ses_tail")),
            }
        )
        delivered = []
        if failure == "tail":
            s.pages["tail"] = {"data": [], "cursor": {"next": True}}
        elif failure in {"meta", "source", "complete"}:
            s.state.reject = (
                COMPLETE if failure == "complete" else META,
                int(failure == "source"),
            )
        else:

            async def hook(value):
                if value == ("strict", COMPLETE):
                    if failure == "marker":
                        s.kv.set_error = True
                    else:
                        asyncio.current_task().cancel()
                        await asyncio.sleep(0)

            s.state.hook = hook
        try:
            expected = (
                asyncio.CancelledError if failure == "cancel" else RuntimeProtocolError
            )
            with pytest.raises(expected):
                delivered.append(await s.sync.reconcile())
            assert delivered == []
            assert s.window._inventory_ticket is None
            assert s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"] is False
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("count", [1024, 1025])
def test_reference_collection_exact_1024_bound_never_returns_truncated_success(count):
    async def run():
        rows = [native(f"ses_reference_{i}") for i in range(count)]
        pages = {}
        for offset in range(0, count, 100):
            cursor = None if offset == 0 else f"page-{offset}"
            following = f"page-{offset + 100}" if offset + 100 < count else None
            pages[cursor] = page(*rows[offset : offset + 100], next_cursor=following)
        s = await setup(pages=pages)
        try:
            if count == 1024:
                result = await s.sync.reconcile()
                assert result.observed_sessions == result.acknowledged_sessions == 1024
                assert len(result.references) == 1024
                assert len({reference[0] for reference in result.references}) == 1024
                assert len({reference[1] for reference in result.references}) == 1024
                assert [reference[0] for reference in result.references] == [
                    row["id"] for row in rows
                ]
                assert len(s.sent[-1][0]["params"]["sessions"]) == 1024
                assert result.complete_acknowledged
            else:
                with pytest.raises(OpenCodeInventoryCapacity):
                    await s.sync.reconcile()
                assert COMPLETE not in methods(s)
                assert s.kv.get(SOURCE_IDENTITY_KEY)["inventoryAcked"] is False
            assert len(s.reads) == 11
        finally:
            await s.client.aclose()

    asyncio.run(run())
