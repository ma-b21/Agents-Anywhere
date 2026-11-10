from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_opencode_identity import TARGET, never_fetch
from test_opencode_timeline import tool
from test_opencode_timeline_index import layout
from test_opencode_timeline_parts import prepare, projection
from test_opencode_timeline_publish import changed
from test_opencode_timeline_publish import setup as publisher_setup
from test_opencode_timeline_receipts import saved

from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.instance_models import RuntimeSourceKey
from connector.runtimes.opencode import timeline_batches as batch_module
from connector.runtimes.opencode import timeline_publish as publish_module
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.runtimes.opencode.timeline_index import INDEX_BINDING_KEY
from connector.runtimes.opencode.timeline_missing_publish import MissingMessagePublisher
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY

HASH = hashlib.sha256(b"msg_one").hexdigest()


async def setup(tmp_path, *, count=1, saved_parts=True):
    state = await publisher_setup(tmp_path)
    state.original = None
    if saved_parts:
        state.original = prepare(
            state.ledger,
            state.args,
            projection(
                state.args,
                [tool(tool_id=f"tool_{index}") for index in range(count)],
            ),
        )
    state.layout = layout(state.index, state.args["source"], ["msg_two"])
    state.index.missing_message_page(state.args["source"], "ses_one", state.layout)
    state.missing = MissingMessagePublisher(
        index=state.index,
        host=state.host,
        source=state.args["source"],
        window=state.window,
        runtime_id=state.args["runtime_id"],
        publication_lock=state.lock,
    )
    return state


async def publish(state, *, guard=lambda: None, ticket=None):
    return await state.missing.publish_missing(
        "ses_one",
        state.layout,
        HASH,
        ticket=state.ticket if ticket is None else ticket,
        guard=guard,
    )


def assert_released(state):
    assert state.missing._journal._active is None
    assert state.publisher._journal._active is None
    assert not state.lock.locked()
    assert state.state.active == 0


def assert_no_ack(state):
    assert all(row["accepted_revision"] is None for row in saved(state.index))


def rebound_host(state, field):
    namespace = state.host.session_namespace

    class FixedNamespaceHost(RuntimeInstanceHost):
        @property
        def session_namespace(self):
            return namespace

    if field == "connector_id":
        base = copy.copy(state.host.base)
        base._connector_id = "different-connector"
        return FixedNamespaceHost(base, state.host.instance)
    if field == "runtime_type":
        return replace(
            state.host,
            instance=RuntimeInstanceSpec(state.args["runtime_id"], "codex", "Other"),
        )
    if field == "runtime_id":
        return replace(
            state.host,
            instance=RuntimeInstanceSpec("rti_other", "opencode", "Other"),
        )
    if field == "source_key":
        return FixedNamespaceHost(
            state.host.base,
            state.host.instance,
            RuntimeSourceKey("generation", "different-source"),
        )

    class DifferentNamespaceHost(RuntimeInstanceHost):
        @property
        def session_namespace(self):
            return namespace + ":different"

    return DifferentNamespaceHost(state.host.base, state.host.instance)


def test_guard_is_required_and_missing_publisher_has_only_its_hash_business_entry(
    tmp_path,
):
    async def run():
        state = await setup(tmp_path)
        binding = state.kv.get(INDEX_BINDING_KEY)
        assert not hasattr(state.missing, "publish_message")
        with pytest.raises(TypeError):
            await state.missing.publish_missing(
                "ses_one", state.layout, HASH, ticket=state.ticket
            )
        assert state.kv.get(INDEX_BINDING_KEY) == binding
        assert saved(state.index) == [] and state.sent == []
        assert_released(state)

    asyncio.run(run())


@pytest.mark.parametrize("guard", [None, False, 1, "completed", []])
def test_noncallable_guard_cannot_prepare_or_publish_missing_message(tmp_path, guard):
    async def run():
        state = await setup(tmp_path)
        binding = state.kv.get(INDEX_BINDING_KEY)
        with pytest.raises(TypeError):
            await publish(state, guard=guard)
        assert state.kv.get(INDEX_BINDING_KEY) == binding
        assert saved(state.index) == [] and state.sent == []
        assert_released(state)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["async", "coroutine", "future", "false"])
def test_guard_must_complete_synchronously_and_return_none(tmp_path, kind):
    async def run():
        state = await setup(tmp_path)
        binding = state.kv.get(INDEX_BINDING_KEY)
        coroutines = []
        future = asyncio.get_running_loop().create_future()

        async def async_guard():
            return None

        def coroutine_guard():
            result = async_guard()
            coroutines.append(result)
            return result

        guard = {
            "async": async_guard,
            "coroutine": coroutine_guard,
            "future": lambda: future,
            "false": lambda: False,
        }[kind]
        with pytest.raises(ValueError):
            await publish(state, guard=guard)
        assert all(
            inspect.getcoroutinestate(result) == inspect.CORO_CLOSED
            for result in coroutines
        )
        future.cancel()
        assert state.kv.get(INDEX_BINDING_KEY) == binding
        assert saved(state.index) == [] and state.sent == []
        assert_released(state)

    asyncio.run(run())


def test_missing_without_saved_parts_returns_none_without_revision_or_send(tmp_path):
    async def run():
        state = await setup(tmp_path, saved_parts=False)
        binding = state.kv.get(INDEX_BINDING_KEY)
        calls = []
        assert await publish(state, guard=lambda: calls.append("checked")) is None
        assert calls and state.kv.get(INDEX_BINDING_KEY) == binding
        assert saved(state.index) == [] and state.sent == []
        assert state.window.is_current(state.ticket)
        assert_released(state)
        state.notifier.assert_not_awaited()
        state.legacy.assert_not_awaited()

    asyncio.run(run())


def test_missing_publication_uses_actual_scoped_strict_host_and_receipt_journal(
    tmp_path,
):
    async def run():
        state = await setup(tmp_path)
        result = await publish(state)
        assert result.fully_accepted and result.representation_complete
        assert result.request_count == result.requests_sent == 1
        assert result.item_count == result.accepted_items == 2
        wire = state.sent[0][0]["params"]
        assert wire["runtime"] == "opencode"
        assert wire["runtimeId"] == state.args["runtime_id"]
        assert wire["complete"] is False
        assert [(item["id"], item["orderSeq"]) for item in wire["items"]] == [
            (item.id, item.order_seq) for item in state.original.items
        ]
        assert all(
            item["source"]["itemType"] == "removedMessage"
            and item["content"][PROJECTION_CONTENT_KEY]["hidden"] is True
            and item["content"][PROJECTION_CONTENT_KEY]["partial"] is False
            and (item["type"], item["status"], item["role"])
            == ("system", "done", "system")
            for item in wire["items"]
        )
        assert "msg_one" not in json.dumps(state.sent)
        assert {row["accepted_revision"] for row in saved(state.index)} == {
            result.revision
        }
        assert all(row["pending_revision"] is None for row in saved(state.index))
        assert state.window.is_current(state.ticket)
        assert state.window.dirty_sessions == ("ses_one",)
        assert_released(state)
        state.notifier.assert_not_awaited()
        state.legacy.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("cross_batch", [False, True])
def test_partial_receipt_keeps_rejected_and_unsent_missing_items_pending(
    tmp_path, monkeypatch, cross_batch
):
    async def run():
        count = 205 if cross_batch else 101
        state = await setup(tmp_path, count=count)
        if cross_batch:
            monkeypatch.setattr(batch_module, "MAX_STRICT_INGEST_ITEMS", 2)
        state.state.response = {
            "accepted": 1,
            "rejected": [
                {"index": 1, "method": "timeline.sync", "code": "unavailable"}
            ],
        }
        result = await publish(state)
        assert result.request_count == (2 if cross_batch else 1)
        assert result.requests_sent == 1 and len(state.sent) == 1
        assert result.item_count == count + 1 and result.accepted_items == 100
        assert not result.fully_accepted and result.representation_complete
        assert (
            sum(row["accepted_revision"] is not None for row in saved(state.index))
            == 100
        )
        assert (
            sum(row["pending_revision"] is not None for row in saved(state.index))
            == count + 1 - 100
        )
        assert state.window.is_current(state.ticket)
        assert_released(state)

    asyncio.run(run())


def test_later_batch_rejection_preserves_prior_ack_and_keeps_remaining_rows_pending(
    tmp_path, monkeypatch
):
    async def run():
        state = await setup(tmp_path, count=205)
        monkeypatch.setattr(batch_module, "MAX_STRICT_INGEST_ITEMS", 1)

        async def reject_second(notifications):
            if len(state.sent) == 2:
                state.state.response = {
                    "accepted": 0,
                    "rejected": [
                        {
                            "index": index,
                            "method": "timeline.sync",
                            "code": "unavailable",
                        }
                        for index in range(len(notifications))
                    ],
                }

        state.state.hook = reject_second
        result = await publish(state)
        assert result.request_count == 3 and result.requests_sent == 2
        assert len(state.sent) == 2 and result.accepted_items == 100
        assert result.item_count == 206 and not result.fully_accepted
        assert (
            sum(row["accepted_revision"] is not None for row in saved(state.index))
            == 100
        )
        assert (
            sum(row["pending_revision"] is not None for row in saved(state.index))
            == 106
        )
        assert state.window.is_current(state.ticket)
        assert_released(state)

    asyncio.run(run())


def test_ticket_invalidated_while_waiting_lock_cannot_prepare_missing_rows(tmp_path):
    async def run():
        state = await setup(tmp_path)
        binding = state.kv.get(INDEX_BINDING_KEY)
        await state.lock.acquire()
        task = asyncio.create_task(publish(state))
        await asyncio.sleep(0)
        changed(state)
        state.lock.release()
        with pytest.raises(OpenCodeCalibrationChanged):
            await task
        assert state.kv.get(INDEX_BINDING_KEY) == binding
        assert saved(state.index) == [] and state.sent == []
        assert_released(state)

    asyncio.run(run())


@pytest.mark.parametrize(
    "field",
    ["connector_id", "runtime_type", "runtime_id", "source_key", "session_namespace"],
)
@pytest.mark.parametrize("phase", ["missing", "native"])
def test_each_host_binding_field_changed_after_host_await_prevents_ack(
    tmp_path, field, phase
):
    async def run():
        state = await setup(tmp_path)
        publisher = state.missing if phase == "missing" else state.publisher
        if phase == "native":
            layout(state.index, state.args["source"], ["msg_one", "msg_two"])

        async def rebind(_):
            publisher._host = rebound_host(state, field)

        state.state.hook = rebind
        with pytest.raises((OpenCodeCalibrationChanged, ValueError)):
            if phase == "missing":
                await publish(state)
            else:
                await publisher.publish_message(
                    "ses_one",
                    "msg_one",
                    projection(state.args, [tool(tool_id="tool_0")]),
                    ticket=state.ticket,
                )
        assert len(state.sent) == 1
        assert_no_ack(state)
        assert all(row["pending_revision"] is not None for row in saved(state.index))
        assert_released(state)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["ticket", "source", "same_generation"])
def test_source_or_ticket_changed_after_host_await_prevents_missing_ack(tmp_path, kind):
    async def run():
        state = await setup(tmp_path)

        async def invalidate(_):
            if kind == "ticket":
                changed(state)
            else:
                state.args["identity"].fence()
                if kind == "same_generation":
                    current = await state.args["identity"].calibrate(
                        TARGET, never_fetch
                    )
                    assert current.generation == state.args["source"].generation
                    assert current.calibration_id != state.args["source"].calibration_id

        state.state.hook = invalidate
        with pytest.raises((OpenCodeCalibrationChanged, SourceIdentityError)):
            await publish(state)
        assert len(state.sent) == 1
        assert_no_ack(state)
        assert_released(state)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["ticket", "source", "host"])
def test_guard_returning_none_after_synchronous_invalidation_is_rechecked_before_ack(
    tmp_path, kind
):
    async def run():
        state = await setup(tmp_path)

        def guard():
            if not state.sent:
                return
            if kind == "ticket":
                changed(state)
            elif kind == "source":
                state.args["identity"].fence()
            else:
                state.missing._host = rebound_host(state, "session_namespace")

        with pytest.raises((OpenCodeCalibrationChanged, SourceIdentityError)):
            await publish(state, guard=guard)
        assert len(state.sent) == 1
        assert_no_ack(state)
        assert_released(state)

    asyncio.run(run())


def test_guard_invalidating_ticket_before_preparation_causes_zero_revision_or_send(
    tmp_path,
):
    async def run():
        state = await setup(tmp_path)
        binding = state.kv.get(INDEX_BINDING_KEY)

        def guard():
            changed(state)

        with pytest.raises(OpenCodeCalibrationChanged):
            await publish(state, guard=guard)
        assert state.kv.get(INDEX_BINDING_KEY) == binding
        assert saved(state.index) == [] and state.sent == []
        assert_released(state)

    asyncio.run(run())


@pytest.mark.parametrize("point", ["lock", "network", "guard", "between_batches"])
def test_cancellation_propagates_and_releases_only_owned_lock_and_missing_attempt(
    tmp_path, monkeypatch, point
):
    async def run():
        state = await setup(tmp_path, count=205 if point == "between_batches" else 1)
        entered, release = asyncio.Event(), asyncio.Event()
        guard = lambda: None
        if point == "lock":
            await state.lock.acquire()
        elif point == "network":

            async def block(_):
                entered.set()
                await release.wait()

            state.state.hook = block
        elif point == "guard":

            def cancelled_guard():
                if state.sent:
                    raise asyncio.CancelledError()

            guard = cancelled_guard
        else:
            monkeypatch.setattr(batch_module, "MAX_STRICT_INGEST_ITEMS", 2)

            async def block_yield(_):
                entered.set()
                await release.wait()

            monkeypatch.setattr(
                publish_module, "asyncio", SimpleNamespace(sleep=block_yield)
            )
        task = asyncio.create_task(publish(state, guard=guard))
        if point == "lock":
            await asyncio.sleep(0)
        elif point != "guard":
            await asyncio.wait_for(entered.wait(), 5)
        if point != "guard":
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state.missing._journal._active is None
        if point == "lock":
            assert state.lock.locked() and saved(state.index) == [] and state.sent == []
            state.lock.release()
        else:
            assert_released(state)
            assert any(
                row["pending_revision"] is not None for row in saved(state.index)
            )
        if point != "between_batches":
            assert_no_ack(state)
        else:
            assert any(
                row["accepted_revision"] is not None for row in saved(state.index)
            )
        assert state.window.is_current(state.ticket)

    asyncio.run(run())


def test_complete_hidden_publication_then_native_restore_reuses_original_ids_and_slots(
    tmp_path,
):
    async def run():
        state = await setup(tmp_path)
        hidden = await publish(state)
        assert hidden.fully_accepted
        layout(state.index, state.args["source"], ["msg_one", "msg_two"])
        restored = await state.publisher.publish_message(
            "ses_one",
            "msg_one",
            projection(state.args, [tool(tool_id="tool_0")]),
            ticket=state.ticket,
        )
        assert restored.fully_accepted and restored.revision > hidden.revision
        first = state.sent[0][0]["params"]["items"]
        latest = state.sent[-1][0]["params"]["items"]
        assert [(item["id"], item["orderSeq"]) for item in first] == [
            (item["id"], item["orderSeq"]) for item in latest
        ]
        assert not latest[1]["content"][PROJECTION_CONTENT_KEY]["hidden"]
        assert {row["accepted_revision"] for row in saved(state.index)} == {
            restored.revision
        }
        assert_released(state)
        assert state.publisher._journal._active is None

    asyncio.run(run())
