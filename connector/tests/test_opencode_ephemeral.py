"""Synthetic pinned shapes through real window/SSE/runtime/Host components."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest
from test_opencode_live_subscription import (
    CONNECTED,
    FIXTURE,
    frame,
    make_subscriber,
    running,
    send,
)
from test_opencode_live_subscription import (
    setup as subscriber_setup,
)
from test_opencode_live_subscription import (
    until as subscriber_until,
)
from test_opencode_read_sync import close, connect, idle, setup, until

from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.window import LiveEventWindow, WindowLimits

KINDS = (
    "session.text.delta",
    "session.reasoning.delta",
    "session.tool.input.delta",
    "session.tool.progress",
)


def ephemeral(kind=KINDS[0], native="ses_one"):
    data = {"sessionID": native, "assistantMessageID": "msg_synthetic"}
    if kind in KINDS[:2]:
        data.update(ordinal=0, delta="合成\n")
    elif kind == KINDS[2]:
        data.update(id="tool_synthetic", delta='{"合成":')
    else:
        data.update(id="tool_synthetic", metadata={"progress": [1, None, True]})
    return {
        "type": kind,
        "id": "evt_synthetic",
        "created": 1700000000000.25,
        "location": {"directory": "D:/合成/项目", "workspaceID": "wrk_synthetic"},
        "metadata": {"synthetic": True},
        "data": data,
    }


def prepared(**limits):
    window = LiveEventWindow(WindowLimits(**limits))
    window.open()
    proof = window.seal_session(window.begin_session("ses_one"))
    other = window.begin_session("ses_other")
    inventory = window.begin_inventory()
    return window, proof, other, inventory


@pytest.mark.parametrize("kind", KINDS)
def test_verified_fragments_preserve_all_original_rest_capabilities(kind):
    window, proof, other, inventory = prepared()
    own = window.begin_session("ses_active")
    initial = (window.epoch, window.runtime_dirty, window.dirty_sessions)
    value = ephemeral(kind)
    result = window.admit(value, session_id="ses_one")
    assert result is not None and result.ephemeral
    assert window.is_sealed(proof)
    assert window.is_current(other) and window.is_current(own)
    assert window.is_current(inventory)
    assert initial == (window.epoch, window.runtime_dirty, window.dirty_sessions)
    value["data"]["sessionID"] = "ses_mutated"
    assert result.decode()["data"]["sessionID"] == "ses_one"
    assert "合成" not in repr(result)
    assert window.pop() is result and not window.buffered_bytes
    assert window.append(ephemeral(kind), session_id="ses_active") is True
    # Mismatched verified payload/hint is a global conservative change.
    assert not window.is_current(own) and not window.is_current(other)
    assert not window.is_sealed(proof) and not window.is_current(inventory)


MUTATIONS = (
    ("durable-null", lambda e: e.update(durable=None)),
    ("durable-empty", lambda e: e.update(durable={})),
    ("durable", lambda e: e.update(durable={"seq": 1, "version": 1})),
    ("unknown-field", lambda e: e.update(unknown=True)),
    ("no-created", lambda e: e.pop("created")),
    ("bool-created", lambda e: e.update(created=True)),
    ("str-created", lambda e: e.update(created="1")),
    ("huge-created", lambda e: e.update(created=10**400)),
    ("no-event-id", lambda e: e.pop("id")),
    ("bad-event-id", lambda e: e.update(id="wrong")),
    ("metadata-null", lambda e: e.update(metadata=None)),
    ("location-null", lambda e: e.update(location=None)),
    ("location-extra", lambda e: e["location"].update(extra=1)),
    ("location-wrong", lambda e: e.update(location={"directory": 1})),
    ("workspace-null", lambda e: e["location"].update(workspaceID=None)),
    ("workspace-wrong", lambda e: e["location"].update(workspaceID="bad")),
    ("no-message", lambda e: e["data"].pop("assistantMessageID")),
    ("bad-message", lambda e: e["data"].update(assistantMessageID="bad")),
    ("data-extra", lambda e: e["data"].update(text="durable?")),
    ("no-session", lambda e: e["data"].pop("sessionID")),
    ("bad-session", lambda e: e["data"].update(sessionID="ses_/bad")),
    ("data-array", lambda e: e.update(data=[])),
    ("unknown-type", lambda e: e.update(type="session.unknown.delta")),
)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name,mutate", MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_ephemeral_name_cannot_bypass_fence_with_unverified_shape(kind, name, mutate):
    window, proof, other, inventory = prepared()
    value = ephemeral(kind)
    mutate(value)
    result = window.admit(value, session_id="ses_one")
    assert result is not None and not result.ephemeral
    assert not window.is_sealed(proof) and not window.is_current(inventory)
    assert window.is_current(other)  # ordinary session-scoped fallback
    assert "ses_one" in window.dirty_sessions


@pytest.mark.parametrize("kind", KINDS[:2])
@pytest.mark.parametrize("ordinal", [None, True, -1, 0.5, "0", 10**400])
def test_ordinal_is_nonnegative_integer_not_bool(kind, ordinal):
    window, proof, _, inventory = prepared()
    value = ephemeral(kind)
    value["data"]["ordinal"] = ordinal
    assert not window.admit(value, session_id="ses_one").ephemeral
    assert not window.is_sealed(proof) and not window.is_current(inventory)


@pytest.mark.parametrize("kind", KINDS)
def test_type_specific_payload_cannot_pass_with_wrong_value_type(kind):
    window, proof, _, _ = prepared()
    value = ephemeral(kind)
    value["data"]["metadata" if kind == KINDS[-1] else "delta"] = []
    assert not window.admit(value, session_id="ses_one").ephemeral
    assert not window.is_sealed(proof)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "\ud800", object()])
def test_non_json_or_unicode_event_fences_without_retaining_secret(kind, bad):
    window, proof, other, inventory = prepared()
    value = ephemeral(kind)
    value["metadata"]["private"] = bad
    with pytest.raises(OpenCodeProtocolError) as caught:
        window.admit(value, session_id="ses_one")
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert not window.is_sealed(proof) and not window.is_current(other)
    assert not window.is_current(inventory) and not window.buffered_bytes


@pytest.mark.parametrize("budget", ["count", "bytes", "single"])
def test_ephemeral_overflow_still_globally_revokes_original_capabilities(budget):
    value = ephemeral()
    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
    window, proof, other, inventory = prepared(
        **{
            "count": {"max_events": 1},
            "bytes": {"max_bytes": size},
            "single": {"max_event_bytes": size - 1},
        }[budget]
    )
    if budget != "single":
        assert window.admit(value, session_id="ses_one").ephemeral
    epoch = window.epoch
    assert window.admit(value, session_id="ses_one") is None
    assert window.epoch == epoch + 1 and not window.buffered_events
    assert not window.is_sealed(proof) and not window.is_current(other)
    assert not window.is_current(inventory)


@pytest.mark.parametrize("kind", KINDS)
def test_actual_sse_admission_notifies_ephemeral_only_after_preserving_proof(kind):
    async def run():
        s = await subscriber_setup()
        notices = []
        s.subscriber = make_subscriber(s, notify=lambda *args: notices.append(args))
        async with running(s):
            await subscriber_until(lambda: s.window.connected)
            await send(s, CONNECTED)
            proof = s.window.seal_session(s.window.begin_session("ses_one"))
            inventory = s.window.begin_inventory()
            await send(s, ephemeral(kind))
            assert notices[-1] == ("ephemeral", "ses_one")
            assert s.window.is_sealed(proof) and s.window.is_current(inventory)
            assert s.window.pop().ephemeral
            value = ephemeral(kind)
            value["durable"] = None
            await send(s, value)
            assert notices[-1] == ("changed", "ses_one")
            assert not s.window.is_sealed(proof) and not s.window.is_current(inventory)

    asyncio.run(run())


def test_pinned_complete_text_delta_fixture_uses_actual_ephemeral_lane():
    async def run():
        s = await subscriber_setup()
        notices = []
        s.subscriber = make_subscriber(s, notify=lambda *args: notices.append(args))
        async with running(s):
            await subscriber_until(lambda: s.window.connected)
            await send(s, CONNECTED)
            delta = next(e for e in FIXTURE if e["type"] == KINDS[0])
            native = delta["data"]["sessionID"]
            ticket = s.window.begin_session(native)
            await send(s, delta)
            assert notices[-1] == ("ephemeral", native)
            assert s.window.is_current(ticket) and s.window.pop().ephemeral

    asyncio.run(run())


def test_ephemeral_overflow_notifies_changed_global_instead_of_false_noop():
    async def run():
        s = await subscriber_setup(window_limits=WindowLimits(max_events=1))
        notices = []
        s.subscriber = make_subscriber(s, notify=lambda *args: notices.append(args))
        async with running(s):
            await subscriber_until(lambda: s.window.connected)
            await send(s, CONNECTED)
            ticket = s.window.begin_session("ses_one")
            await send(s, ephemeral())
            assert s.window.is_current(ticket)
            await send(s, ephemeral())
            assert notices[-1] == ("changed", None)
            assert not s.window.is_current(ticket) and not s.window.buffered_events

    asyncio.run(run())


async def runtime_send(s, value):
    stream = s.streams[-1]
    before = stream.reads
    stream.queue.put_nowait(frame(value))
    await subscriber_until(lambda: stream.reads > before)
    await asyncio.sleep(0)


@pytest.mark.parametrize("phase", ["inventory", "state", "full"])
def test_continuous_ephemeral_does_not_starve_real_runtime_reads(tmp_path, phase):
    async def run():
        s = await setup(tmp_path, count=1)
        entered, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        producer = None
        count = 0
        target = {
            "inventory": "/api/session",
            "state": "/api/session/active",
            "full": "/api/session/ses_0/message",
        }[phase]

        async def hook(value):
            if value == ("read", target):
                entered.set()
                await release.wait()

        async def pump():
            nonlocal count
            while not stop.is_set():
                await runtime_send(s, ephemeral(KINDS[count % 4], "ses_0"))
                count += 1

        try:
            if phase == "full":
                await connect(s)
                await idle(s)
            s.hook = hook
            if phase == "full":
                s.sync.request("ses_0")
            else:
                await connect(s)
            await until(entered.is_set)
            version = s.sync._version
            inventory_version = s.sync._inventory_version
            producer = asyncio.create_task(pump())
            await until(lambda: count >= 32)
            assert s.sync._version == version
            assert s.sync._inventory_version == inventory_version
            release.set()
            await idle(s)  # producer still running; no quiescence prerequisite
            assert not producer.done() and not stop.is_set()
            assert len(s.sync._known) == 1
            assert s.counts["/api/session"] == 1
            states = [
                i
                for batch in s.sent
                for i in batch
                if i["method"] == "session.state.updated"
            ]
            assert states
            if phase == "full":
                assert s.sync.state("ses_0") is not None
                assert s.sync.snapshot("ses_0")
                assert s.counts[target] == 2
            else:
                assert not any(p.endswith("/message") for p in s.reads)
                assert s.sync._window.clean_proof_count == 0
            stop.set()
            await producer
            before = (list(s.reads), copy.deepcopy(s.sent), s.sync._version)
            for i in range(40):
                await runtime_send(s, ephemeral(KINDS[i % 4], "ses_unknown"))
            assert before == (s.reads, s.sent, s.sync._version)
            assert not s.sync._window.buffered_bytes
            assert not s.sync._full_pending and not s.sync._state_pending
            assert s.sync._pool.worker_count == 0 and len(s.sync._tasks) == 2
        finally:
            stop.set()
            release.set()
            if producer:
                await asyncio.gather(producer, return_exceptions=True)
            await close(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", KINDS)
def test_optional_envelope_and_native_empty_strings_follow_schema(kind):
    window, proof, _, inventory = prepared()
    value = ephemeral(kind)
    value.pop("location")
    value.pop("metadata")
    value["created"] = -0.25  # Schema.Finite, not the session timestamp schema.
    value["data"]["assistantMessageID"] = "msg_"
    if "delta" in value["data"]:
        value["data"]["delta"] = ""
    if "id" in value["data"]:
        value["data"]["id"] = ""  # Tool IDs have no prefix/nonempty constraint.
    assert window.admit(value, session_id="ses_one").ephemeral
    assert window.is_sealed(proof) and window.is_current(inventory)


def test_sealed_cache_survives_long_stream_but_durable_end_forces_recovery(tmp_path):
    async def run():
        s = await setup(tmp_path, count=2)
        entered = asyncio.Event()

        async def hook(value):
            if value == ("read", "/api/session/ses_0"):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            s.sync.request("ses_0")
            s.sync.request("ses_1")
            await idle(s)
            original = s.sync._pool._entries["ses_0"].owner._attempt
            state = s.sync.state("ses_0")
            snapshot = s.sync.snapshot("ses_0")
            other = s.sync.snapshot("ses_1")
            before = (list(s.reads), copy.deepcopy(s.sent), s.sync._version)
            for i in range(4096):  # More than an undrained window's hard cap.
                await runtime_send(s, ephemeral(KINDS[i % 4], "ses_0"))
            assert before == (s.reads, s.sent, s.sync._version)
            assert s.sync._pool._entries["ses_0"].owner._attempt is original
            assert s.sync.state("ses_0") == state
            assert s.sync.snapshot("ses_0") == snapshot
            assert s.sync.snapshot("ses_1") == other
            assert not s.sync._window.buffered_bytes
            assert s.sync._pool.worker_count == 0
            ended = {
                "type": "session.text.ended",
                "id": "evt_synthetic_end",
                "created": 1700000000010,
                "durable": {"aggregateID": "ses_0", "seq": 31, "version": 1},
                "data": {
                    "sessionID": "ses_0",
                    "assistantMessageID": "msg_synthetic",
                    "ordinal": 0,
                    "text": "完整合成终值",
                },
            }
            s.hook = hook
            await runtime_send(s, ended)
            await until(entered.is_set)
            assert s.sync.state("ses_0") is None
            with pytest.raises(NoticeSnapshotNotReady):
                s.sync.snapshot("ses_0")
            assert s.sync.snapshot("ses_1") == other
            s.release.set()
            await until(lambda: s.counts["/api/session/ses_0/message"] >= 4)
            await idle(s)
            assert s.sync._pool._entries["ses_0"].owner._attempt is not original
            assert s.sync.state("ses_0") is not None
            assert s.counts["/api/session"] == 1
        finally:
            await close(s)

    asyncio.run(run())


def test_controller_does_not_swallow_epoch_change_as_ephemeral(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            await idle(s)
            version = s.sync._version
            s.sync._window.require_runtime_reconcile()
            s.sync._notify("ephemeral", "ses_0")
            assert s.sync._version == version + 1
            assert s.sync._reset_needed and s.sync._inventory_needed
            assert "ses_0" in s.sync._state_pending
            await idle(s)
        finally:
            await close(s)

    asyncio.run(run())


def test_ephemeral_notification_still_checks_original_source_before_noop(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            await idle(s)
            s.identity.fence()
            s.sync._notify("ephemeral", "ses_0")
            assert s.sync._terminal
            await until(lambda: all(task.done() for task in s.sync._tasks))
            assert s.sync._pool.worker_count == 0
        finally:
            await close(s)

    asyncio.run(run())
