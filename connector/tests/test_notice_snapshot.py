from __future__ import annotations

import asyncio
import copy
import subprocess
import sys
from pathlib import Path

import pytest
from test_notice_delivery import LEASE, SCOPE, notice, receipt

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import AgentRuntime, RuntimeIdentity
from connector.runtime_protocol.instance_binding import RuntimeInstance
from connector.runtime_protocol.instance_models import RuntimeInstanceSpec
from connector.runtime_protocol.notice_outbox import (
    NoticeSnapshotNotReady,
    ReliableNoticeOutbox,
)
from connector.runtime_protocol.notice_snapshot_contract import (
    NoticeSnapshotError,
    snapshot_json,
    validate_notice_snapshot,
)
from connector.server.runtime_session_rpc import read_session_notices


def envelope(*, pending=True):
    return {
        "version": 1,
        "scope": dict(SCOPE),
        "leaseId": LEASE,
        "complete": True,
        "notices": [notice()] if pending else [],
        "watermarks": [{"noticeId": "n", "revision": 1, "settled": not pending}],
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(version=True),
        lambda p: p.update(complete=1),
        lambda p: p.update(complete=False),
        lambda p: p.update(leaseId="A" * 64),
        lambda p: p.update(extra=1),
        lambda p: p["scope"].update(runtime="codex"),
        lambda p: p["scope"].update(runtimeId=""),
        lambda p: p["scope"].update(extra=1),
        lambda p: p.update(notices=()),
        lambda p: p.update(watermarks=[]),
        lambda p: p["watermarks"].append(copy.deepcopy(p["watermarks"][0])),
        lambda p: p["watermarks"][0].update(revision=True),
        lambda p: p["watermarks"][0].update(revision=2**53),
        lambda p: p["watermarks"][0].update(settled=True),
        lambda p: p["watermarks"][0].update(settled=0),
        lambda p: p["watermarks"][0].update(extra=True),
        lambda p: p["notices"].append(copy.deepcopy(p["notices"][0])),
        lambda p: p["notices"][0].update(revision=2),
        lambda p: p["notices"][0].update(status="resolved"),
        lambda p: p["notices"][0].update(status="unknown"),
        lambda p: p["notices"][0].update(sessionId="other"),
        lambda p: p["notices"][0]["source"].update(runtimeId="other"),
        lambda p: p["notices"][0].update(context={"x": float("nan")}),
        lambda p: p["notices"][0].update(context={1: "key"}),
        lambda p: p["notices"][0].update(title="\ud800"),
        lambda p: p["notices"][0].update(title="x" * (128 * 1024)),
    ],
)
def test_invalid_snapshot(change):
    value = envelope()
    change(value)
    with pytest.raises(NoticeSnapshotError):
        validate_notice_snapshot(value)


def test_depth_counts_and_maximum_default_identity_budget():
    value = envelope(pending=False)
    value["watermarks"] = [
        {"noticeId": f"n{i}", "revision": 1, "settled": True} for i in range(4608)
    ]
    assert validate_notice_snapshot(value) is value
    value["watermarks"].append({"noticeId": "overflow", "revision": 1, "settled": True})
    with pytest.raises(NoticeSnapshotError):
        validate_notice_snapshot(value)


def test_full_default_pending_and_fact_counts_and_total_utf8_budget():
    value = envelope()
    value["notices"] = [notice(f"n{i}") for i in range(512)]
    value["watermarks"] = [
        {"noticeId": f"n{i}", "revision": 1, "settled": False} for i in range(512)
    ] + [{"noticeId": f"old{i}", "revision": 2, "settled": True} for i in range(4096)]
    assert validate_notice_snapshot(value) is value
    # Each notice is below 128 KiB, but the envelope exceeds 8 MiB.
    value["notices"] = [notice(f"n{i}", title="中" * 22000) for i in range(130)]
    value["watermarks"] = [
        {"noticeId": f"n{i}", "revision": 1, "settled": False} for i in range(130)
    ]
    with pytest.raises(NoticeSnapshotError, match="byte budget"):
        validate_notice_snapshot(value)
    value = envelope()
    value["notices"] *= 513
    with pytest.raises(NoticeSnapshotError):
        validate_notice_snapshot(value)
    value = envelope()
    child = {}
    value["notices"][0]["context"] = child
    for _ in range(129):
        child["x"] = {}
        child = child["x"]
    with pytest.raises(NoticeSnapshotError):
        validate_notice_snapshot(value)


def test_outbox_read_only_ack_atomicity_reconnect_and_compaction(tmp_path):
    async def exercise():
        async def deliver(items):
            return receipt(items)["results"]

        store = JsonKeyValueStore(tmp_path / "kv.json")
        box = ReliableNoticeOutbox(
            store,
            "box",
            session_id="session",
            runtime_id="opencode",
            source_namespace="source",
            deliver=deliver,
        )
        with pytest.raises(NoticeSnapshotNotReady):
            box.authoritative_snapshot()

        async def empty():
            return []

        await box.reconcile(empty)
        baseline = box.authoritative_snapshot()
        assert baseline["complete"] is True and baseline["notices"] == []
        box.put(notice())
        before = box.snapshot()
        with pytest.raises(NoticeSnapshotNotReady):
            box.authoritative_snapshot()
        assert box.snapshot() == before and not box.needs_resync
        await box.drain()
        opened = box.authoritative_snapshot()
        assert opened["notices"][0]["revision"] == 1
        opened["notices"][0]["title"] = "must not mutate storage"
        assert box.authoritative_snapshot()["notices"][0]["title"] == "Choose"
        box.put(notice(status="resolved"))
        with pytest.raises(NoticeSnapshotNotReady):
            box.authoritative_snapshot()
        await box.drain()
        terminal = box.authoritative_snapshot()
        assert terminal["notices"] == []
        assert terminal["watermarks"] == [
            {"noticeId": "n", "revision": 2, "settled": True}
        ]
        assert box.compact_settled() == 1
        with pytest.raises(NoticeSnapshotNotReady):
            box.authoritative_snapshot()
        await box.reconcile(empty)
        assert box.authoritative_snapshot()["watermarks"] == terminal["watermarks"]
        restarted = ReliableNoticeOutbox(
            store,
            "box",
            session_id="session",
            runtime_id="opencode",
            source_namespace="source",
            deliver=deliver,
        )
        with pytest.raises(NoticeSnapshotNotReady):
            restarted.authoritative_snapshot()
        await restarted.reconcile(empty)
        assert (
            restarted.authoritative_snapshot()["watermarks"] == terminal["watermarks"]
        )
        restarted.require_reconcile()
        with pytest.raises(NoticeSnapshotNotReady):
            restarted.authoritative_snapshot()

    asyncio.run(exercise())


def test_inflight_ack_of_older_revision_cannot_make_snapshot_ready(tmp_path):
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def deliver(items):
            if items[0]["operation"] == "upsert":
                entered.set()
                await release.wait()
            return receipt(items)["results"]

        box = ReliableNoticeOutbox(
            JsonKeyValueStore(tmp_path / "kv.json"),
            "box",
            session_id="session",
            runtime_id="opencode",
            source_namespace="source",
            deliver=deliver,
        )

        async def empty():
            return []

        await box.reconcile(empty)
        box.put(notice())
        task = asyncio.create_task(box.drain())
        await entered.wait()
        box.put(notice(status="resolved"))
        release.set()
        await task
        with pytest.raises(NoticeSnapshotNotReady):
            box.authoritative_snapshot()
        await box.drain()
        assert box.authoritative_snapshot()["watermarks"][0]["revision"] == 2

    asyncio.run(exercise())


class Runtime(AgentRuntime):
    @property
    def identity(self):
        return RuntimeIdentity(
            runtime="opencode", runtime_version="test", runtime_id="opencode"
        )


def test_optional_rpc_fallback_and_instance_binding():
    async def exercise():
        runtime = Runtime()
        assert await runtime.get_session_notice_snapshot("session") is None
        assert await read_session_notices(runtime, {"sessionId": "session"}) == {
            "notices": []
        }

        async def read(*_):
            return envelope()

        runtime.get_session_notice_snapshot = read
        result = await read_session_notices(runtime, {"sessionId": "session"})
        assert result["notices"] == result["noticeSnapshot"]["notices"]
        assert "createdAt" not in result["notices"][0]  # no model defaults injected
        wrapped = RuntimeInstance(
            RuntimeInstanceSpec(
                runtime_id="opencode", runtime_type="opencode", name="OpenCode"
            ),
            runtime,
        )
        assert await wrapped.get_session_notice_snapshot("session") == envelope()
        with pytest.raises(NoticeSnapshotError):
            await wrapped.get_session_notice_snapshot("other")
        other = RuntimeInstance(
            RuntimeInstanceSpec(
                runtime_id="rti_other", runtime_type="opencode", name="Other"
            ),
            runtime,
        )
        with pytest.raises(NoticeSnapshotError):
            await other.get_session_notice_snapshot("session")
        with pytest.raises(NoticeSnapshotError):
            await read_session_notices(runtime, {"sessionId": "other"})

    asyncio.run(exercise())


def test_generated_contract_is_fresh():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-m", "scripts.export_notice_snapshot_module", "--check"],
        cwd=root / "server",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("value", ["\ud800", float("inf"), {1: "bad key"}])
def test_invalid_json_error_does_not_retain_remote_payload(value):
    with pytest.raises(NoticeSnapshotError) as error:
        snapshot_json(value)
    assert error.value.__context__ is None
    assert error.value.__cause__ is None
