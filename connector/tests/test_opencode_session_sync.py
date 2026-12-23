from __future__ import annotations

import asyncio
import copy
import json

import httpx
import pytest
from test_opencode_client import fixture
from test_opencode_identity import MemoryKV, admitted

from connector.runtime_protocol import RuntimeHostClient
from connector.runtime_protocol.ingest_receipt import IngestUnitReceipt
from connector.runtimes.opencode.checkpoints import (
    CHECKPOINT_KEY,
    OpenCodeCheckpointError,
)
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import OpenCodeHTTPError, OpenCodeProtocolError
from connector.runtimes.opencode.identity import (
    SOURCE_IDENTITY_KEY,
    SourceIdentityError,
)
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
    SessionReconciler,
)
from connector.runtimes.opencode.window import LiveEventWindow
from connector.server.runtime_host import ConnectorRuntimeHost

NATIVE_ID = "ses_fixture_a"
METHODS = ("session.meta.upsert", "session.source.updated", "session.state.updated")
PATHS = (
    f"/api/session/{NATIVE_ID}",
    "/api/session/active",
    f"/api/session/{NATIVE_ID}/inbox",
    f"/api/session/{NATIVE_ID}/permission",
    f"/api/session/{NATIVE_ID}/form",
)


def responses():
    return {
        path: copy.deepcopy(fixture(name)["response"]["json"])
        for path, name in zip(
            PATHS,
            (
                "session.failed",
                "active",
                "inbox",
                "permission.pending",
                "forms.pending",
            ),
            strict=True,
        )
    }


class Host(RuntimeHostClient):
    def __init__(self, kv):
        self.kv = kv
        self.sent = []
        self.hook = None
        self.receipts = tuple(
            IngestUnitReceipt(i, method, True) for i, method in enumerate(METHODS)
        )

    @property
    def connector_id(self):
        return "test-connector"

    @property
    def runtime_kv(self):
        return self.kv

    async def publish_runtime_notifications_strict(
        self, runtime, notifications, runtime_id=None
    ):
        assert runtime == "opencode" and runtime_id == "rti_fixture"
        pending = self.kv.values[CHECKPOINT_KEY]["entries"][0]["pending"]
        assert set(pending) == {"meta", "source", "state"}
        self.sent.append(copy.deepcopy(notifications))
        if self.hook:
            await self.hook()
        return self.receipts


async def setup(*, kv=None, values=None, read_hook=None):
    kv = kv or MemoryKV()
    identity, source, _ = await admitted(kv)
    host = Host(kv)
    window = LiveEventWindow()
    window.open()
    values = values if values is not None else responses()
    requests = []

    async def handle(request):
        requests.append(request.url.path)
        if read_hook:
            await read_hook(request.url.path, identity, window)
        value = values[request.url.path]
        if isinstance(value, int):
            return httpx.Response(value, json={"private-prompt": "never-forward"})
        return httpx.Response(200, json=value)

    client = OpenCodeClient(
        OpenCodeEndpoint("http://127.0.0.1:43210"),
        transport=httpx.MockTransport(handle),
    )
    sync = SessionReconciler(
        client=client,
        host=host,
        identity=identity,
        source=source,
        window=window,
        runtime_id="rti_fixture",
    )
    return kv, identity, source, host, window, client, sync, requests


def test_pinned_native_reads_strict_publication_ack_digests_but_not_whole_session_clean():
    async def run():
        kv, identity, source, host, window, client, sync, requests = await setup()
        async with client:
            result = await sync.reconcile(NATIVE_ID)
        assert requests == list(PATHS)
        assert result.projections_acknowledged
        assert result.state.status == "waiting_approval"
        assert result.state.metadata["inboxCount"] == 1
        assert result.state.metadata["activityCalibrated"]
        assert window.is_current(result.ticket)
        assert window.dirty_sessions == (NATIVE_ID,) and window.runtime_dirty
        assert not window.mark_inventory_reconciled(window.begin_inventory())
        sent = host.sent[0]
        assert tuple(row["method"] for row in sent) == METHODS
        assert all(
            row["params"]["sessionId"] == identity.session_id(source, NATIVE_ID)
            for row in sent
        )
        assert sent[0]["params"]["lastActivityAt"] == result.meta.ordering_time
        assert "orderingTime" not in sent[0]["params"]
        assert sent[1]["params"]["availability"] == "available"
        assert all("turnId" not in row["params"] for row in sent)
        row = kv.values[CHECKPOINT_KEY]["entries"][0]
        assert row["pending"] == {} and set(row["acked"]) == {"meta", "source", "state"}
        serialized = json.dumps(kv.values[CHECKPOINT_KEY])
        assert (
            "strategy" not in serialized
            and "项目" not in serialized
            and NATIVE_ID not in serialized
        )
        assert kv.values[SOURCE_IDENTITY_KEY]["anchors"] == [
            {"id": NATIVE_ID, "created": result.native.stamp.created}
        ]
        assert kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"] is False
        assert kv.values["unrelated"] == {"must": "survive"}

    asyncio.run(run())


@pytest.mark.parametrize("rejected", [0, 1, 2])
def test_partial_rejection_commits_only_accepted_units_and_meta_controls_anchor(
    rejected,
):
    async def run():
        kv, _, _, host, window, client, sync, _ = await setup()
        host.receipts = tuple(
            IngestUnitReceipt(
                i, method, i != rejected, "rejected" if i == rejected else None
            )
            for i, method in enumerate(METHODS)
        )
        async with client:
            result = await sync.reconcile(NATIVE_ID)
        rejected_unit = ("meta", "source", "state")[rejected]
        assert not result.projections_acknowledged
        row = kv.values[CHECKPOINT_KEY]["entries"][0]
        assert set(row["pending"]) == {rejected_unit}
        assert set(row["acked"]) == {"meta", "source", "state"} - {rejected_unit}
        assert bool(kv.values[SOURCE_IDENTITY_KEY]["anchors"]) == (rejected != 0)
        assert window.dirty_sessions == (NATIVE_ID,)

    asyncio.run(run())


@pytest.mark.parametrize("index", range(5))
@pytest.mark.parametrize("reset", ["local", "global", "disconnect", "source"])
def test_each_native_await_is_fenced_before_any_publication(index, reset):
    async def hook(path, identity, window):
        if path != PATHS[index]:
            return
        if reset == "source":
            identity.fence()
        elif reset == "disconnect":
            window.close()
        else:
            window.append(
                {"type": "test.changed", "data": {}},
                session_id=NATIVE_ID if reset == "local" else None,
            )

    async def run():
        kv, _, _, host, _, client, sync, requests = await setup(read_hook=hook)
        async with client:
            with pytest.raises(
                SourceIdentityError if reset == "source" else OpenCodeCalibrationChanged
            ):
                await sync.reconcile(NATIVE_ID)
        assert len(requests) == index + 1
        assert not host.sent and CHECKPOINT_KEY not in kv.values

    asyncio.run(run())


@pytest.mark.parametrize("reset", ["local", "global", "source", "reopen"])
def test_event_or_source_change_while_waiting_for_ack_leaves_pending_not_acknowledged(
    reset,
):
    async def run():
        kv, identity, _, host, window, client, sync, _ = await setup()

        async def hook():
            if reset == "source":
                identity.fence()
            elif reset == "reopen":
                window.close()
                window.open()
            else:
                window.append(
                    {"type": "test.changed", "data": {}},
                    session_id=NATIVE_ID if reset == "local" else None,
                )

        host.hook = hook
        async with client:
            with pytest.raises(
                SourceIdentityError if reset == "source" else OpenCodeCalibrationChanged
            ):
                await sync.reconcile(NATIVE_ID)
        row = kv.values[CHECKPOINT_KEY]["entries"][0]
        assert not row["acked"] and set(row["pending"]) == {"meta", "source", "state"}
        assert not kv.values[SOURCE_IDENTITY_KEY]["anchors"]

    asyncio.run(run())


def test_unrelated_session_event_does_not_discard_current_session_ack():
    async def run():
        _, _, _, host, window, client, sync, _ = await setup()

        async def hook():
            window.append({"type": "test.changed", "data": {}}, session_id="ses_other")

        host.hook = hook
        async with client:
            result = await sync.reconcile(NATIVE_ID)
        assert result.projections_acknowledged and window.is_current(result.ticket)
        assert set(window.dirty_sessions) == {NATIVE_ID, "ses_other"}

    asyncio.run(run())


@pytest.mark.parametrize(
    "receipts",
    [
        None,
        (),
        [],
        (IngestUnitReceipt(0, METHODS[0], True),),
        tuple(IngestUnitReceipt(0, method, True) for method in METHODS),
        (
            IngestUnitReceipt(0, METHODS[0], True),
            IngestUnitReceipt(1, METHODS[1], True),
            IngestUnitReceipt(2, "wrong", True),
        ),
        (
            IngestUnitReceipt(0, METHODS[0], True),
            IngestUnitReceipt(1, METHODS[1], True),
            IngestUnitReceipt(2, METHODS[2], 1),
        ),
        (
            IngestUnitReceipt(0, METHODS[0], True),
            IngestUnitReceipt(1, METHODS[1], True),
            IngestUnitReceipt(2, METHODS[2], False, "private prompt"),
        ),
    ],
)
def test_malformed_receipt_commits_no_unit_or_anchor(receipts):
    async def run():
        kv, _, _, host, _, client, sync, _ = await setup()
        host.receipts = receipts
        async with client:
            with pytest.raises(OpenCodeProtocolError) as caught:
                await sync.reconcile(NATIVE_ID)
        assert caught.value.__context__ is None
        assert not kv.values[SOURCE_IDENTITY_KEY]["anchors"]
        assert kv.values[CHECKPOINT_KEY]["entries"][0]["acked"] == {}

    asyncio.run(run())


@pytest.mark.parametrize("path_index", range(5))
@pytest.mark.parametrize(
    "bad", [{}, {"data": None}, {"data": [], "extra": True}, {"data": [None]}]
)
def test_invalid_native_envelope_never_becomes_false_empty(path_index, bad):
    async def run():
        values = responses()
        values[PATHS[path_index]] = bad
        kv, _, _, host, _, client, sync, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await sync.reconcile(NATIVE_ID)
        assert not host.sent and CHECKPOINT_KEY not in kv.values

    asyncio.run(run())


@pytest.mark.parametrize("index", [2, 3, 4])
@pytest.mark.parametrize("change", ["scope", "duplicate", "id"])
def test_pending_rows_are_scope_checked_without_interpreting_their_private_body(
    index, change
):
    async def run():
        values = responses()
        rows = values[PATHS[index]]["data"]
        if change == "scope":
            rows[0]["sessionID"] = "global"
        elif change == "duplicate":
            rows.append(copy.deepcopy(rows[0]))
        else:
            rows[0]["id"] = "other"
        _, _, _, host, _, client, sync, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await sync.reconcile(NATIVE_ID)
        assert not host.sent

    asyncio.run(run())


@pytest.mark.parametrize("with_user", [False, True])
def test_plan_switch_reminder_allows_next_prompt_but_keeps_queued_user_steer(with_user):
    async def run():
        values = responses()
        values[PATHS[0]]["data"]["outcome"] = "succeeded"
        values[PATHS[1]] = {"data": {}}
        reminder = {
            "sessionID": NATIVE_ID,
            "id": "msg_reminder",
            "type": "synthetic",
            "delivery": "steer",
        }
        rows = [reminder]
        if with_user:
            rows.append({**reminder, "id": "msg_user", "type": "user"})
        values[PATHS[2]] = {"data": rows}
        values[PATHS[3]] = values[PATHS[4]] = {"data": []}
        _, _, _, _, _, client, sync, _ = await setup(values=values)
        async with client:
            result = await sync.reconcile(NATIVE_ID)
        assert result.state.status == ("pending" if with_user else "idle")
        assert result.state.metadata["inboxCount"] == int(with_user)

    asyncio.run(run())


@pytest.mark.parametrize(
    "outcome,active,inbox,status",
    [
        ("failed", False, False, "error"),
        ("failed", False, True, "pending"),
        ("failed", True, False, "running"),
        ("succeeded", False, False, "idle"),
    ],
)
def test_empty_pending_uses_native_stamp_and_inbox_precedes_historical_failure(
    outcome, active, inbox, status
):
    async def run():
        values = responses()
        values[PATHS[0]]["data"]["outcome"] = outcome
        values[PATHS[1]] = {"data": {NATIVE_ID: {"type": "running"}} if active else {}}
        if not inbox:
            values[PATHS[2]] = {"data": []}
        values[PATHS[3]] = values[PATHS[4]] = {"data": []}
        _, _, _, _, _, client, sync, _ = await setup(values=values)
        async with client:
            result = await sync.reconcile(NATIVE_ID)
        assert result.state.status == status
        assert result.state.metadata["activityCalibrated"]

    asyncio.run(run())


@pytest.mark.parametrize("code", [401, 404, 500])
def test_native_read_failure_does_not_publish_missing_or_mark_inventory_complete(code):
    async def run():
        values = responses()
        values[PATHS[0]] = code
        kv, _, _, host, window, client, sync, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeHTTPError):
                await sync.reconcile(NATIVE_ID)
        assert not host.sent and window.dirty_sessions == (NATIVE_ID,)
        assert not kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"]

    asyncio.run(run())


def test_network_error_after_admission_is_sanitized_no_automatic_replay():
    async def run():
        kv, _, _, host, _, client, sync, _ = await setup()

        async def hook():
            raise OSError("private-prompt secret-token")

        host.hook = hook
        async with client:
            with pytest.raises(OpenCodeProjectionUnavailable) as caught:
                await sync.reconcile(NATIVE_ID)
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert "secret-token" not in repr(caught.value)
        assert (
            len(host.sent) == 1 and not kv.values[CHECKPOINT_KEY]["entries"][0]["acked"]
        )

    asyncio.run(run())


def test_cancelled_ack_keeps_pending_and_does_not_spawn_replay_task():
    async def run():
        kv, _, _, host, _, client, sync, _ = await setup()
        waiting = asyncio.Event()

        async def hook():
            waiting.set()
            await asyncio.Event().wait()

        host.hook = hook
        async with client:
            task = asyncio.create_task(sync.reconcile(NATIVE_ID))
            await waiting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert (
            len(host.sent) == 1 and not kv.values[CHECKPOINT_KEY]["entries"][0]["acked"]
        )
        assert not kv.values[SOURCE_IDENTITY_KEY]["anchors"]

    asyncio.run(run())


@pytest.mark.parametrize("when", ["prepare", "ack"])
def test_disk_write_failure_fences_source_and_keeps_unacknowledged_fact(when):
    async def run():
        kv, identity, source, host, _, client, sync, _ = await setup()

        async def hook():
            # Preserve source anchor write to exercise the checkpoint ACK write.
            original = kv.set

            def fail_checkpoint(key, value):
                if key == CHECKPOINT_KEY:
                    raise OSError("synthetic-secret")
                original(key, value)

            kv.set = fail_checkpoint

        if when == "prepare":
            kv.set_error = True
        else:
            host.hook = hook
        async with client:
            with pytest.raises(OpenCodeCheckpointError) as caught:
                await sync.reconcile(NATIVE_ID)
        assert caught.value.__context__ is None
        with pytest.raises(SourceIdentityError):
            identity.assert_current(source)
        assert len(host.sent) == (when == "ack")
        if when == "ack":
            assert not kv.values[CHECKPOINT_KEY]["entries"][0]["acked"]

    asyncio.run(run())


def test_repeated_reconciliation_reads_and_publishes_current_facts_instead_of_trusting_old_ack():
    async def run():
        values = responses()
        kv, _, _, host, window, client, sync, requests = await setup(values=values)
        async with client:
            await sync.reconcile(NATIVE_ID)
            values[PATHS[0]]["data"]["title"] = "new title"
            first_attempt = kv.values[CHECKPOINT_KEY]["entries"][0]["attempt"]
            window.require_runtime_reconcile()
            second = await sync.reconcile(NATIVE_ID)
        assert len(requests) == 10 and len(host.sent) == 2
        assert second.meta.title == "new title"
        assert kv.values[CHECKPOINT_KEY]["entries"][0]["attempt"] != first_attempt
        assert host.sent[1][0]["params"]["title"] == "new title"

    asyncio.run(run())


def test_changed_previously_acked_anchor_is_fenced_before_publication():
    async def run():
        values = responses()
        kv, identity, source, host, _, client, sync, requests = await setup(
            values=values
        )
        await identity.record_anchor_after_ack(
            source, NATIVE_ID, values[PATHS[0]]["data"]["time"]["created"] - 0.125
        )
        async with client:
            with pytest.raises(SourceIdentityError):
                await sync.reconcile(NATIVE_ID)
        assert requests == [PATHS[0]] and not host.sent
        assert CHECKPOINT_KEY not in kv.values

    asyncio.run(run())


def test_event_during_source_anchor_await_prevents_projection_checkpoint_commit():
    async def run():
        kv, identity, _, _, window, client, sync, _ = await setup()
        original = identity.record_anchor_after_ack

        async def record(*args):
            await original(*args)
            window.append({"type": "test.changed", "data": {}}, session_id=NATIVE_ID)

        identity.record_anchor_after_ack = record
        async with client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await sync.reconcile(NATIVE_ID)
        assert not kv.values[CHECKPOINT_KEY]["entries"][0]["acked"]

    asyncio.run(run())


def test_concurrent_callers_are_serialized_and_old_ticket_cannot_finish_second_read():
    async def run():
        _, _, _, host, window, client, sync, requests = await setup()
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def hook():
            if len(host.sent) == 1:
                waiting.set()
                await release.wait()

        host.hook = hook
        async with client:
            first = asyncio.create_task(sync.reconcile(NATIVE_ID))
            await waiting.wait()
            second = asyncio.create_task(sync.reconcile(NATIVE_ID))
            await asyncio.sleep(0)
            assert len(requests) == 5 and len(host.sent) == 1
            release.set()
            a, b = await asyncio.gather(first, second)
        assert len(requests) == 10 and len(host.sent) == 2
        assert not window.is_current(a.ticket) and window.is_current(b.ticket)

    asyncio.run(run())


@pytest.mark.parametrize("rejected", [None, 2])
def test_actual_connector_host_strict_callback_bridge_preserves_partial_receipt_boundaries(
    rejected,
):
    async def run():
        kv, identity, source, _, window, client, _, _ = await setup()
        sent = []

        async def forbidden(*_args):
            raise AssertionError("Must never call legacy notifier/ingest")

        async def strict(items):
            sent.append(copy.deepcopy(items))
            return {
                "accepted": 3 if rejected is None else 2,
                "rejected": []
                if rejected is None
                else [
                    {
                        "index": rejected,
                        "method": METHODS[rejected],
                        "code": "invalid_state",
                    }
                ],
            }

        host = ConnectorRuntimeHost(
            "test-connector",
            forbidden,
            forbidden,
            ingest_notifications=forbidden,
            strict_ingest_notifications=strict,
        )
        host._runtime_kv = kv
        sync = SessionReconciler(
            client=client,
            host=host,
            identity=identity,
            source=source,
            window=window,
            runtime_id="rti_fixture",
        )
        async with client:
            result = await sync.reconcile(NATIVE_ID)
        assert len(sent) == 1
        assert result.projections_acknowledged == (rejected is None)
        row = kv.values[CHECKPOINT_KEY]["entries"][0]
        assert set(row["pending"]) == (set() if rejected is None else {"state"})
        assert all(item["params"]["runtimeId"] == "rti_fixture" for item in sent[0])

    asyncio.run(run())


@pytest.mark.parametrize("index,prefix", [(3, "per"), (4, "frm_")])
def test_blocking_pending_lists_over_budget_never_claim_empty_or_publish(index, prefix):
    async def run():
        values = responses()
        values[PATHS[index]] = {
            "data": [{"id": f"{prefix}{i}", "sessionID": NATIVE_ID} for i in range(513)]
        }
        _, _, _, host, _, client, sync, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await sync.reconcile(NATIVE_ID)
        assert not host.sent

    asyncio.run(run())


@pytest.mark.parametrize(
    "active",
    [
        {"private-prompt": {"type": "running"}},
        {NATIVE_ID: {"type": "idle"}},
        {NATIVE_ID: {"type": "running", "extra": "secret"}},
    ],
)
def test_invalid_active_map_does_not_erase_uncertainty(active):
    async def run():
        values = responses()
        values[PATHS[1]] = {"data": active}
        _, _, _, host, _, client, sync, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await sync.reconcile(NATIVE_ID)
        assert not host.sent

    asyncio.run(run())


def test_new_reconciler_after_ack_loss_reads_changed_native_facts_not_old_pending_payload():
    async def run():
        values = responses()
        kv, identity, source, host, window, client, sync, requests = await setup(
            values=values
        )

        async def fail():
            raise OSError("synthetic-private-error")

        host.hook = fail
        async with client:
            with pytest.raises(OpenCodeProjectionUnavailable):
                await sync.reconcile(NATIVE_ID)
            old = kv.values[CHECKPOINT_KEY]["entries"][0]["pending"]["meta"]
            values[PATHS[0]]["data"]["title"] = "current native title"
            host.hook = None
            window.require_runtime_reconcile()
            fresh = SessionReconciler(
                client=client,
                host=host,
                identity=identity,
                source=source,
                window=window,
                runtime_id="rti_fixture",
            )
            result = await fresh.reconcile(NATIVE_ID)
        assert len(requests) == 10 and len(host.sent) == 2
        assert result.meta.title == "current native title"
        row = kv.values[CHECKPOINT_KEY]["entries"][0]
        assert not row["pending"] and row["acked"]["meta"] != old

    asyncio.run(run())


@pytest.mark.parametrize("index,bad_id", [(2, "msgX"), (4, "frmX")])
def test_pinned_id_prefix_requires_underscore_for_message_and_form(index, bad_id):
    async def run():
        values = responses()
        values[PATHS[index]]["data"][0]["id"] = bad_id
        _, _, _, host, _, client, sync, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await sync.reconcile(NATIVE_ID)
        assert not host.sent

    asyncio.run(run())
