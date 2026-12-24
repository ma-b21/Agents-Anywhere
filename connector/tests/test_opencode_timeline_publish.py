from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_opencode_identity import TARGET, challenge, never_fetch
from test_opencode_timeline import tool
from test_opencode_timeline_parts import prepare, projection
from test_opencode_timeline_parts import setup as parts_setup
from test_opencode_timeline_receipts import saved

from connector.runtime_protocol import RuntimeInstanceSpec, timeline_content_hash
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode import timeline_batches as batch_module
from connector.runtimes.opencode import timeline_publish as module
from connector.runtimes.opencode.identity import SourceIdentityError, SourceTarget
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.timeline_index import (
    INDEX_BINDING_KEY,
    OpenCodeIndexError,
)
from connector.runtimes.opencode.timeline_publish import TimelinePublisher
from connector.runtimes.opencode.window import LiveEventWindow
from connector.server.runtime_host import ConnectorRuntimeHost


async def setup(tmp_path):
    kv, index, ledger, args = await parts_setup(tmp_path)
    window = LiveEventWindow()
    window.open()
    ticket = window.begin_session("ses_one")
    state = SimpleNamespace(hook=None, response=None, active=0, max_active=0)
    sent = []

    async def capture(notifications):
        state.active += 1
        state.max_active = max(state.active, state.max_active)
        try:
            for notification in notifications:
                params = notification["params"]
                assert params["runtime"] == "opencode"
                assert params["runtimeId"] == args["runtime_id"]
                assert params["sessionId"] == args["identity"].session_id(
                    args["source"], "ses_one"
                )
                assert (
                    params["externalSessionId"] == "ses_one"
                    and params["complete"] is False
                )
                for item in params["items"]:
                    row = next(
                        row
                        for row in saved(index)
                        if row["item"] == item["id"].removeprefix("opencode-item-")
                    )
                    assert (
                        row["pending_revision"] == item["revision"] and row["attempt"]
                    )
            sent.append(copy.deepcopy(notifications))
            if state.hook:
                await state.hook(notifications)
            return (
                state.response
                if state.response is not None
                else {"accepted": len(notifications), "rejected": []}
            )
        finally:
            state.active -= 1

    notifier, legacy = AsyncMock(), AsyncMock()
    host = RuntimeInstanceHost(
        ConnectorRuntimeHost(
            "conn_test",
            notifier,
            AsyncMock(),
            ingest_notifications=legacy,
            strict_ingest_notifications=capture,
        ),
        RuntimeInstanceSpec(args["runtime_id"], "opencode", "Open"),
    )
    lock = asyncio.Lock()
    publisher = TimelinePublisher(
        index=index,
        host=host,
        source=args["source"],
        window=window,
        runtime_id=args["runtime_id"],
        publication_lock=lock,
    )
    return SimpleNamespace(
        kv=kv,
        index=index,
        ledger=ledger,
        args=args,
        window=window,
        ticket=ticket,
        state=state,
        sent=sent,
        host=host,
        lock=lock,
        publisher=publisher,
        notifier=notifier,
        legacy=legacy,
    )


async def publish(s, parts=(), *, message="msg_one", ticket=None):
    return await s.publisher.publish_message(
        "ses_one",
        message,
        projection(s.args, parts, message=message),
        ticket=s.ticket if ticket is None else ticket,
    )


def changed(s):
    s.window.append(
        {"type": "message.updated", "data": {"sessionID": "ses_one"}},
        session_id="ses_one",
    )


@pytest.mark.parametrize("response", ["ok", "partial", "invalid", "changed", "cancel"])
def test_archive_batch_keeps_independent_fenced_receipts(tmp_path, response):
    async def run():
        s = await setup(tmp_path)
        entries = [
            (mid, projection(s.args, [tool(tool_id=f"tool_{mid}")], message=mid))
            for mid in ("msg_one", "msg_two")
        ]
        events = []
        s.publisher.on_message = lambda *args: events.append(args[1])

        async def hook(notifications):
            assert len(notifications) == 2
            if response == "changed":
                changed(s)
            if response == "cancel":
                raise asyncio.CancelledError()

        s.state.hook = hook
        if response == "partial":
            s.state.response = {
                "accepted": 1,
                "rejected": [{"index": 0, "method": "timeline.sync", "code": "busy"}],
            }
        elif response == "invalid":
            s.state.response = {"accepted": 1, "rejected": []}
        call = s.publisher.publish_archive(
            "ses_one", entries, ticket=s.ticket, guard=lambda: None
        )
        if response in {"ok", "partial"}:
            results = await call
            assert [r.fully_accepted for r in results] == [response == "ok", True]
        else:
            error = {
                "changed": OpenCodeCalibrationChanged,
                "invalid": OpenCodeProjectionUnavailable,
                "cancel": asyncio.CancelledError,
            }[response]
            with pytest.raises(error):
                await call
        assert not s.lock.locked() and len(s.sent) == 1
        expected = {"ok": ["msg_one", "msg_two"], "partial": ["msg_two"]}.get(
            response, []
        )
        assert events == expected
        rows = {row["item"]: row for row in saved(s.index)}
        for (mid, _), notice in zip(entries, s.sent[0], strict=True):
            for item in notice["params"]["items"]:
                row = rows[item["id"].removeprefix("opencode-item-")]
                assert (row["accepted_revision"] == item["revision"]) == (
                    mid in expected
                )
                assert (row["pending_revision"] is None) == (mid in expected)

    asyncio.run(run())


def test_archive_receipts_are_remapped_after_a_multi_unit_message(tmp_path):
    async def run():
        s = await setup(tmp_path)
        entries = [
            (
                "msg_one",
                projection(s.args, [tool(tool_id=f"tool_{i}") for i in range(101)]),
            ),
            ("msg_two", projection(s.args, message="msg_two")),
        ]
        s.state.response = {
            "accepted": 2,
            "rejected": [{"index": 1, "method": "timeline.sync", "code": "busy"}],
        }
        first, second = await s.publisher.publish_archive(
            "ses_one", entries, ticket=s.ticket, guard=lambda: None
        )
        assert [len(n["params"]["items"]) for n in s.sent[0]] == [100, 2, 1]
        assert len(s.sent) == 1
        assert (first.accepted_items, second.accepted_items) == (100, 1)
        assert not first.fully_accepted and second.fully_accepted
        assert sum(r["pending_revision"] is not None for r in saved(s.index)) == 2

    asyncio.run(run())


@pytest.mark.parametrize("large_count", [6, 22])
def test_archive_keeps_the_byte_limit_and_splits_oversized_plans(tmp_path, large_count):
    async def run():
        s = await setup(tmp_path)
        entries = [
            (
                mid,
                projection(
                    s.args,
                    [{"type": "text", "text": "中文" * 9000}] * large_count,
                    message=mid,
                ),
            )
            for mid in ("msg_one", "msg_two")
        ]
        results = await s.publisher.publish_archive(
            "ses_one", entries, ticket=s.ticket, guard=lambda: None
        )
        assert all(r.fully_accepted for r in results)
        assert len(s.sent) == sum(r.request_count for r in results) >= 2
        assert all((r.request_count > 1) == (large_count == 22) for r in results)
        assert all(r["pending_revision"] is None for r in saved(s.index))

    asyncio.run(run())


def test_actual_scoped_host_receipts_and_tool_arguments_without_clearing_window(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path)
        native = tool(tool_id="tool_a")
        native["state"]["input"] = {
            "turnId": "argument",
            "nested": [{"turn_id": "嵌套"}],
        }
        first = await publish(s, [native])
        assert first.fully_accepted and first.representation_complete
        assert first.request_count == first.requests_sent == 1
        assert first.item_count == first.accepted_items == 2
        item = s.sent[0][0]["params"]["items"][1]
        assert item["content"]["input"] == native["state"]["input"]
        assert item["contentHash"] == timeline_content_hash(
            item["type"], item["status"], item["role"], item["content"]
        )
        assert {row["accepted_revision"] for row in saved(s.index)} == {first.revision}
        assert s.publisher._journal._active is None and not s.lock.locked()
        assert s.window.is_current(s.ticket) and s.window.dirty_sessions == ("ses_one",)
        assert s.window.runtime_dirty
        s.notifier.assert_not_awaited()
        s.legacy.assert_not_awaited()
        second = await publish(s, [native])
        assert second.revision > first.revision and len(s.sent) == 2
        assert (
            s.sent[0][0]["params"]["items"][1]["id"]
            == s.sent[1][0]["params"]["items"][1]["id"]
        )

    asyncio.run(run())


def test_partial_notification_receipt_counts_items_not_units_and_retains_rejected(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path)
        s.state.response = {
            "accepted": 1,
            "rejected": [
                {"index": 1, "method": "timeline.sync", "code": "unavailable"}
            ],
        }
        result = await publish(s, [tool(tool_id=f"tool_{i}") for i in range(101)])
        assert result.representation_complete and not result.fully_accepted
        assert result.item_count == 102 and result.accepted_items == 100
        assert sum(row["pending_revision"] is not None for row in saved(s.index)) == 2
        assert s.publisher._journal._active is None and s.window.is_current(s.ticket)

    asyncio.run(run())


def test_partial_first_batch_leaves_later_requests_unsent_and_pending(tmp_path):
    async def run():
        s = await setup(tmp_path)

        async def reject(notifications):
            s.state.response = {
                "accepted": 0,
                "rejected": [
                    {"index": i, "method": "timeline.sync", "code": "unavailable"}
                    for i in range(len(notifications))
                ],
            }

        s.state.hook = reject
        result = await publish(
            s, [{"type": "text", "text": "中文" * 9000} for _ in range(22)]
        )
        assert result.request_count >= 2 and result.requests_sent == 1
        assert result.accepted_items == 0 and not result.fully_accepted
        assert len(s.sent) == 1 and len(saved(s.index)) == 23
        assert all(row["pending_revision"] is not None for row in saved(s.index))
        assert s.publisher._journal._active is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {
            "accepted": 1,
            "rejected": [{"index": 1, "method": "timeline.sync", "code": "bad"}],
        },
    ],
)
def test_network_or_malformed_host_receipt_is_sanitized_without_retry_or_ack(
    tmp_path, response
):
    async def run():
        s = await setup(tmp_path)

        async def fail(_):
            raise OSError("synthetic-secret prompt and URL")

        if response is None:
            s.state.hook = fail
        else:
            s.state.response = response
        with pytest.raises(OpenCodeProjectionUnavailable) as caught:
            await publish(s, [tool(tool_id="tool_a")])
        assert (
            "synthetic-secret" not in str(caught.value)
            and caught.value.__context__ is None
        )
        assert len(s.sent) == 1 and all(
            row["accepted_revision"] is None for row in saved(s.index)
        )
        assert s.publisher._journal._active is None and not s.lock.locked()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "event",
        "disconnect",
        "server_reconnect",
        "recalibrate",
        "new_source",
        "native_reprepare",
    ],
)
def test_change_while_host_waits_prevents_old_ack_from_committing(tmp_path, kind):
    async def run():
        s = await setup(tmp_path)

        async def change(_):
            if kind == "event":
                changed(s)
            elif kind == "disconnect":
                s.window.close()
            elif kind == "server_reconnect":
                s.window.require_runtime_reconcile()
            elif kind == "recalibrate":
                s.args["identity"].fence()
                fresh = await s.args["identity"].calibrate(TARGET, never_fetch)
                assert fresh.generation == s.args["source"].generation
                assert fresh.calibration_id != s.args["source"].calibration_id
            elif kind == "new_source":
                target = SourceTarget(
                    "publisher-new", ("new", 11, "http://127.0.0.1:43213", "2.2.5")
                )
                request = await challenge(s.args["identity"], target)
                await s.args["identity"].calibrate(
                    target,
                    never_fetch,
                    decision="new",
                    confirmation=request.challenge_token,
                )
            else:
                prepare(s.ledger, s.args, projection(s.args, [tool(tool_id="tool_a")]))

        s.state.hook = change
        with pytest.raises((OpenCodeCalibrationChanged, SourceIdentityError)):
            await publish(s, [tool(tool_id="tool_a")])
        assert len(s.sent) == 1 and all(
            row["accepted_revision"] is None for row in saved(s.index)
        )
        assert s.publisher._journal._active is None and not s.lock.locked()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["wrong_session", "inventory", "copied", "expired"])
def test_publisher_does_not_replace_invalid_read_ticket_or_write_ledger(tmp_path, kind):
    async def run():
        s = await setup(tmp_path)
        ticket = s.ticket
        if kind == "wrong_session":
            ticket = s.window.begin_session("ses_other")
        elif kind == "inventory":
            ticket = s.window.begin_inventory()
        elif kind == "copied":
            ticket = module.WindowTicket(ticket.epoch, ticket.serial, ticket.session_id)
        else:
            changed(s)
        binding = s.kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeCalibrationChanged):
            await publish(s, ticket=ticket)
        assert (
            s.kv.get(INDEX_BINDING_KEY) == binding
            and saved(s.index) == []
            and s.sent == []
        )

    asyncio.run(run())


def test_ticket_expired_while_waiting_for_lock_is_checked_before_preparation(tmp_path):
    async def run():
        s = await setup(tmp_path)
        await s.lock.acquire()
        binding = s.kv.get(INDEX_BINDING_KEY)
        task = asyncio.create_task(publish(s))
        await asyncio.sleep(0)
        changed(s)
        s.lock.release()
        with pytest.raises(OpenCodeCalibrationChanged):
            await task
        assert (
            s.kv.get(INDEX_BINDING_KEY) == binding
            and saved(s.index) == []
            and s.sent == []
        )
        assert not s.lock.locked()

    asyncio.run(run())


@pytest.mark.parametrize("point", ["lock", "network", "yield"])
def test_cancellation_propagates_and_releases_only_owned_attempt(
    tmp_path, monkeypatch, point
):
    async def run():
        s = await setup(tmp_path)
        entered, release = asyncio.Event(), asyncio.Event()
        parts = ()
        if point == "lock":
            await s.lock.acquire()
        elif point == "network":

            async def block(_):
                entered.set()
                await release.wait()

            s.state.hook = block
        else:

            async def block_yield(_):
                entered.set()
                await release.wait()

            monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=block_yield))
            parts = [{"type": "text", "text": "中文" * 9000} for _ in range(22)]
        task = asyncio.create_task(publish(s, parts))
        if point == "lock":
            await asyncio.sleep(0)
        else:
            await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert s.publisher._journal._active is None
        if point == "lock":
            assert s.lock.locked() and saved(s.index) == [] and s.sent == []
            s.lock.release()
        else:
            assert not s.lock.locked() and s.state.active == 0
            assert any(row["pending_revision"] is not None for row in saved(s.index))
        assert s.window.is_current(s.ticket)

    asyncio.run(run())


def test_queued_publications_do_not_overlap_or_create_new_attempt_before_lock(tmp_path):
    async def run():
        s = await setup(tmp_path)
        entered, release = asyncio.Event(), asyncio.Event()

        async def block(_):
            entered.set()
            await release.wait()

        s.state.hook = block
        first = asyncio.create_task(publish(s, [tool(tool_id="tool_a")]))
        await asyncio.wait_for(entered.wait(), 5)
        attempt = s.publisher._journal._active
        second = asyncio.create_task(publish(s, message="msg_two"))
        await asyncio.sleep(0)
        assert s.publisher._journal._active is attempt and len(s.sent) == 1
        assert len(saved(s.index)) == 2
        release.set()
        results = await asyncio.gather(first, second)
        assert (
            all(result.fully_accepted for result in results) and s.state.max_active == 1
        )
        assert (
            len(s.sent) == 2
            and s.publisher._journal._active is None
            and not s.lock.locked()
        )

    asyncio.run(run())


def test_event_during_between_batch_yield_stops_remaining_publication(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path)

        async def changed_yield(_):
            changed(s)

        monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=changed_yield))
        with pytest.raises(OpenCodeCalibrationChanged):
            await publish(
                s, [{"type": "text", "text": "中文" * 9000} for _ in range(22)]
            )
        assert len(s.sent) == 1
        assert any(row["accepted_revision"] is not None for row in saved(s.index))
        assert any(row["pending_revision"] is not None for row in saved(s.index))
        assert s.publisher._journal._active is None and not s.lock.locked()

    asyncio.run(run())


@pytest.mark.parametrize("point", ["constructor", "while_sending"])
def test_mismatched_scoped_host_cannot_record_another_runtime_ack(tmp_path, point):
    async def run():
        s = await setup(tmp_path)
        wrong = RuntimeInstanceSpec("rti_wrong", "opencode", "Other")
        if point == "constructor":
            wrong_host = replace(s.host, instance=wrong)
            with pytest.raises(ValueError):
                TimelinePublisher(
                    index=s.index,
                    host=wrong_host,
                    source=s.args["source"],
                    window=s.window,
                    runtime_id=s.args["runtime_id"],
                    publication_lock=s.lock,
                )
            assert saved(s.index) == []
        else:

            async def rebind(_):
                s.publisher._host = replace(s.host, instance=wrong)

            s.state.hook = rebind
            with pytest.raises(ValueError):
                await publish(s)
            assert all(row["accepted_revision"] is None for row in saved(s.index))
            assert s.publisher._journal._active is None

    asyncio.run(run())


def test_hidden_removal_and_partial_receipts_do_not_clear_session_ticket(tmp_path):
    async def run():
        s = await setup(tmp_path)
        await publish(s, [tool(tool_id="tool_a")])
        hidden = await publish(s)
        assert hidden.fully_accepted and hidden.item_count == 2
        assert s.sent[-1][0]["params"]["items"][1]["content"]["opencodeProjection"][
            "hidden"
        ]
        partial = await publish(s, [{"type": "unsupported"}])
        assert partial.fully_accepted and not partial.representation_complete
        assert s.window.is_current(s.ticket) and s.window.dirty_sessions == ("ses_one",)

    asyncio.run(run())


def test_storage_failure_after_remote_acceptance_is_not_reported_as_success(tmp_path):
    async def run():
        s = await setup(tmp_path)

        async def fail_floor(_):
            s.kv.set_error = True

        s.state.hook = fail_floor
        with pytest.raises(OpenCodeIndexError):
            await publish(s)
        assert (
            len(s.sent) == 1
            and s.publisher._journal._active is None
            and not s.lock.locked()
        )
        assert s.window.is_current(s.ticket)

    asyncio.run(run())


def test_same_generation_source_invalidated_during_lock_wait_is_not_replaced(tmp_path):
    async def run():
        s = await setup(tmp_path)
        await s.lock.acquire()
        binding = s.kv.get(INDEX_BINDING_KEY)
        task = asyncio.create_task(publish(s))
        await asyncio.sleep(0)
        s.args["identity"].fence()
        fresh = await s.args["identity"].calibrate(TARGET, never_fetch)
        assert fresh.generation == s.args["source"].generation
        s.lock.release()
        with pytest.raises(SourceIdentityError):
            await task
        assert s.kv.get(INDEX_BINDING_KEY) == binding and saved(s.index) == []
        assert s.sent == [] and not s.lock.locked()

    asyncio.run(run())


def test_mixed_partial_response_stops_later_batch_but_keeps_accepted_items(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path)
        monkeypatch.setattr(batch_module, "MAX_STRICT_INGEST_ITEMS", 2)
        s.state.response = {
            "accepted": 1,
            "rejected": [
                {"index": 1, "method": "timeline.sync", "code": "unavailable"}
            ],
        }
        result = await publish(s, [tool(tool_id=f"tool_{i}") for i in range(205)])
        assert result.request_count == 2 and result.requests_sent == 1
        assert result.item_count == 206 and result.accepted_items == 100
        assert not result.fully_accepted and s.publisher._journal._active is None
        assert (
            sum(row["accepted_revision"] is not None for row in saved(s.index)) == 100
        )
        assert sum(row["pending_revision"] is not None for row in saved(s.index)) == 106

    asyncio.run(run())


def test_event_after_journal_commit_preserves_receipt_but_cannot_report_stable_result(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path)
        original = s.publisher._journal.acknowledge

        def acknowledged_then_changed(*args):
            accepted = original(*args)
            changed(s)
            return accepted

        monkeypatch.setattr(
            s.publisher._journal, "acknowledge", acknowledged_then_changed
        )
        with pytest.raises(OpenCodeCalibrationChanged):
            await publish(s)
        assert all(row["accepted_revision"] is not None for row in saved(s.index))
        assert s.window.dirty_sessions == ("ses_one",) and not s.window.is_current(
            s.ticket
        )
        assert s.publisher._journal._active is None and not s.lock.locked()

    asyncio.run(run())
