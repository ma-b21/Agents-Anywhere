from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from shutil import copyfile

import pytest
from test_opencode_identity import TARGET, challenge, never_fetch
from test_opencode_timeline import tool
from test_opencode_timeline_index import edit, layout
from test_opencode_timeline_parts import prepare, projection
from test_opencode_timeline_parts import setup as parts_setup

from connector.runtime_protocol.ingest_receipt import IngestUnitReceipt
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityError, SourceTarget
from connector.runtimes.opencode.timeline_index import (
    INDEX_BINDING_KEY,
    IndexLimits,
    OpenCodeIndexError,
    TimelineIndex,
)
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_receipts import TimelineReceiptJournal


async def setup(tmp_path, *, count=1):
    kv, index, ledger, args = await parts_setup(tmp_path)
    value = prepare(
        ledger,
        args,
        projection(args, [tool(tool_id=f"tool_{i}") for i in range(count)]),
    )
    journal = TimelineReceiptJournal(index, runtime_id=args["runtime_id"])
    return kv, index, ledger, args, value, journal


def begin(journal, args, value, message="msg_one"):
    return journal.prepare_message(args["source"], "ses_one", message, value)


def response(attempt, batch=0, accepted=None):
    return tuple(
        IngestUnitReceipt(
            i,
            "timeline.sync",
            accepted is None or i in accepted,
            None if accepted is None or i in accepted else "unavailable",
        )
        for i in range(len(attempt.batches[batch].units))
    )


def saved(index):
    with closing(sqlite3.connect(index.path)) as conn:
        conn.row_factory = sqlite3.Row
        return [
            dict(row) for row in conn.execute("SELECT * FROM receipts ORDER BY item")
        ]


def test_construction_no_io_prepare_all_intents_and_full_acceptance(tmp_path):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path, count=3)
        floor = kv.get(INDEX_BINDING_KEY)["revisionFloor"]
        assert saved(index) == [] and journal._active is None
        attempt = begin(journal, args, value)
        assert len(saved(index)) == 4 and attempt is journal._active
        assert {row["attempt"] for row in saved(index)} == {attempt.token}
        assert {row["batch"] for row in saved(index)} == {attempt.batches[0].digest}
        assert {row["pending_revision"] for row in saved(index)} == {value.revision}
        assert all(row["accepted_revision"] is None for row in saved(index))
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == floor + 1
        assert journal.acknowledge(args["source"], attempt, 0, response(attempt)) == {0}
        assert all(
            row["attempt"] is None and row["pending_digest"] is None
            for row in saved(index)
        )
        assert {row["accepted_revision"] for row in saved(index)} == {value.revision}
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == floor + 2
        assert journal._active is None
        with closing(sqlite3.connect(index.path)) as conn:
            assert {row[0] for row in conn.execute("SELECT revision FROM parts")} == {
                value.revision
            }
        with pytest.raises(FrozenInstanceError):
            attempt.token = "forged"
        assert "Tool output" not in repr(attempt) and "notifications" not in repr(
            attempt
        )
        raw = index.path.read_bytes()
        for private in (
            b"tool_0",
            b"Tool output",
            b"msg_one",
            b"ses_one",
            b"notifications",
        ):
            assert private not in raw

    asyncio.run(run())


def test_partial_receipt_advances_only_accepted_notification_items(tmp_path):
    async def run():
        _, index, ledger, args, value, journal = await setup(tmp_path, count=205)
        attempt = begin(journal, args, value)
        assert [len(unit) for unit in attempt.batches[0].units] == [100, 100, 6]
        assert journal.acknowledge(
            args["source"], attempt, 0, response(attempt, accepted={0, 2})
        ) == {0, 2}
        rows = saved(index)
        assert sum(row["accepted_revision"] == value.revision for row in rows) == 106
        assert sum(row["pending_revision"] == value.revision for row in rows) == 100
        assert (
            journal.acknowledge(args["source"], attempt, 0, response(attempt)) is None
        )
        reread = prepare(
            ledger,
            args,
            projection(args, [tool(tool_id=f"tool_{i}") for i in range(205)]),
        )
        fresh = begin(journal, args, reread)
        assert {row["pending_revision"] for row in saved(index)} == {reread.revision}
        assert (
            sum(row["accepted_revision"] == value.revision for row in saved(index))
            == 106
        )
        assert journal.acknowledge(args["source"], fresh, 0, response(fresh)) == {
            0,
            1,
            2,
        }
        assert {row["accepted_revision"] for row in saved(index)} == {reread.revision}

    asyncio.run(run())


def test_all_rejected_consumes_response_without_clearing_pending_or_advancing_floor(
    tmp_path,
):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path)
        attempt = begin(journal, args, value)
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        assert (
            journal.acknowledge(
                args["source"], attempt, 0, response(attempt, accepted=set())
            )
            == frozenset()
        )
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        assert (
            journal.acknowledge(args["source"], attempt, 0, response(attempt)) is None
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        (),
        (None,),
        (IngestUnitReceipt(0, "timeline.sync", True),),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(0, "timeline.sync", True),
        ),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(True, "timeline.sync", True),
        ),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(1, "timeline.itemUpsert", True),
        ),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(1, "timeline.sync", 1),
        ),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(1, "timeline.sync", True, "error"),
        ),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(1, "timeline.sync", False),
        ),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(1, "timeline.sync", False, "private\ntext"),
        ),
        (
            IngestUnitReceipt(0, "timeline.sync", True),
            IngestUnitReceipt(1, "timeline.sync", False, "中文"),
        ),
    ],
)
def test_malformed_or_bad_tail_receipt_cannot_partially_advance(tmp_path, bad):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path, count=101)
        attempt = begin(journal, args, value)
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeProtocolError):
            journal.acknowledge(args["source"], attempt, 0, bad)
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        assert journal.acknowledge(args["source"], attempt, 0, response(attempt)) == {
            0,
            1,
        }

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["copy", "other_journal", "abandoned", "negative", "bool", "overflow"]
)
def test_attempt_is_live_instance_owned_and_bad_indices_do_not_progress(tmp_path, kind):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path)
        attempt = begin(journal, args, value)
        target, index_number = attempt, 0
        if kind == "copy":
            target = replace(attempt)
        elif kind == "other_journal":
            journal = TimelineReceiptJournal(index, runtime_id=args["runtime_id"])
        elif kind == "abandoned":
            journal.abandon(attempt)
        else:
            index_number = {"negative": -1, "bool": False, "overflow": 1}[kind]
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        assert (
            journal.acknowledge(args["source"], target, index_number, response(attempt))
            is None
        )
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


def test_new_prepare_invalidates_whole_old_attempt_even_for_another_message(tmp_path):
    async def run():
        _, index, ledger, args, value, journal = await setup(tmp_path)
        old = begin(journal, args, value)
        other = prepare(
            ledger, args, projection(args, message="msg_two"), message="msg_two"
        )
        fresh = begin(journal, args, other, message="msg_two")
        before = saved(index)
        assert journal.acknowledge(args["source"], old, 0, response(old)) is None
        assert saved(index) == before
        assert journal.acknowledge(args["source"], fresh, 0, response(fresh)) == {0}
        assert sum(row["pending_revision"] is not None for row in saved(index)) == 2

    asyncio.run(run())


def test_native_reprepare_makes_old_ack_stale_even_with_same_digest(tmp_path):
    async def run():
        _, index, ledger, args, value, journal = await setup(tmp_path)
        attempt = begin(journal, args, value)
        fresh = prepare(ledger, args, projection(args, [tool(tool_id="tool_0")]))
        assert fresh.revision > value.revision
        assert PartLedger._digest(fresh.items[1]) == PartLedger._digest(value.items[1])
        before = saved(index)
        assert (
            journal.acknowledge(args["source"], attempt, 0, response(attempt)) is None
        )
        assert saved(index) == before and journal._active is None

    asyncio.run(run())


def test_restart_does_not_replay_or_accept_old_capability_and_preserves_facts(tmp_path):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path)
        old = begin(journal, args, value)
        before = saved(index)
        reopened = TimelineIndex(kv, args["identity"], index.path)
        reopened.initialize(args["source"])
        fresh_journal = TimelineReceiptJournal(reopened, runtime_id=args["runtime_id"])
        assert fresh_journal._active is None and saved(index) == before
        assert fresh_journal.acknowledge(args["source"], old, 0, response(old)) is None
        ledger = PartLedger(reopened, runtime_id=args["runtime_id"])
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_0")]))
        fresh = begin(fresh_journal, args, value)
        assert fresh.token != old.token
        assert fresh_journal.acknowledge(args["source"], fresh, 0, response(fresh)) == {
            0
        }

    asyncio.run(run())


@pytest.mark.parametrize("point", ["prepare", "acknowledge"])
def test_db_commit_then_kv_failure_fences_and_recovers_without_replaying(
    tmp_path, point
):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path)
        attempt = begin(journal, args, value) if point == "acknowledge" else None
        floor = kv.get(INDEX_BINDING_KEY)["revisionFloor"]
        kv.set_error = True
        with pytest.raises(OpenCodeIndexError):
            if point == "prepare":
                begin(journal, args, value)
            else:
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == floor
        assert all(row["accepted_revision"] is not None for row in saved(index)) == (
            point == "acknowledge"
        )
        assert journal._active is None
        with pytest.raises(OpenCodeIndexError):
            begin(journal, args, value)
        kv.set_error = False
        args["source"] = await args["identity"].calibrate(TARGET, never_fetch)
        reopened = TimelineIndex(kv, args["identity"], index.path)
        reopened.initialize(args["source"])
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == floor + 1
        fresh_journal = TimelineReceiptJournal(reopened, runtime_id=args["runtime_id"])
        if attempt:
            assert (
                fresh_journal.acknowledge(args["source"], attempt, 0, response(attempt))
                is None
            )
        ledger = PartLedger(reopened, runtime_id=args["runtime_id"])
        reread = prepare(ledger, args, projection(args, [tool(tool_id="tool_0")]))
        fresh = begin(fresh_journal, args, reread)
        assert fresh_journal.acknowledge(args["source"], fresh, 0, response(fresh)) == {
            0
        }

    asyncio.run(run())


def test_new_generation_clears_receipts_before_foreign_key_parents(tmp_path):
    async def run():
        kv, index, ledger, args, value, journal = await setup(tmp_path)
        old = begin(journal, args, value)
        assert journal.acknowledge(args["source"], old, 0, response(old)) == {0}
        target = SourceTarget(
            "journal-new", ("new", 10, "http://127.0.0.1:43212", "2.2.5")
        )
        request = await challenge(args["identity"], target)
        fresh_source = await args["identity"].calibrate(
            target, never_fetch, decision="new", confirmation=request.challenge_token
        )
        with pytest.raises(SourceIdentityError):
            journal.acknowledge(args["source"], old, 0, response(old))
        index.initialize(fresh_source)
        assert saved(index) == []
        assert kv.get(INDEX_BINDING_KEY)["incarnation"] != old.incarnation
        args["source"] = fresh_source
        layout(index, fresh_source, ["msg_one"])
        value = prepare(ledger, args, projection(args))
        fresh = begin(journal, args, value)
        assert journal.acknowledge(fresh_source, old, 0, response(old)) is None
        assert journal.acknowledge(fresh_source, fresh, 0, response(fresh)) == {0}

    asyncio.run(run())


@pytest.mark.parametrize(
    "mutation",
    [
        "attempt='bad'",
        "batch='bad'",
        "pending_revision=0",
        "pending_digest=NULL",
        "attempt=NULL",
        "accepted_revision=0",
        "accepted_digest=NULL",
        "accepted_revision=999999",
        "pending_revision=999999",
        "accepted_digest='bad'",
        "pending_digest='bad'",
        "attempt=NULL,batch=NULL,pending_revision=NULL,pending_digest=NULL,accepted_revision=NULL,accepted_digest=NULL",
    ],
)
@pytest.mark.parametrize("restart", [False, True])
def test_receipt_corruption_is_rejected_atomically_on_hot_path_and_startup(
    tmp_path, mutation, restart
):
    async def run():
        kv, index, ledger, args, value, journal = await setup(tmp_path)
        first = begin(journal, args, value)
        journal.acknowledge(args["source"], first, 0, response(first))
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_0")]))
        attempt = begin(journal, args, value)
        edit(
            index,
            f"UPDATE receipts SET {mutation} WHERE item=(SELECT MAX(item) FROM receipts)",
        )
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            if restart:
                TimelineIndex(kv, args["identity"], index.path).initialize(
                    args["source"]
                )
            else:
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
        assert caught.value.reason == "storage" and caught.value.__context__ is None
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


@pytest.mark.parametrize("column,value", [("attempt", "1" * 32), ("batch", "1" * 64)])
def test_valid_but_superseded_token_or_batch_cannot_clear_new_pending(
    tmp_path, column, value
):
    async def run():
        _, index, _, args, prepared, journal = await setup(tmp_path)
        attempt = begin(journal, args, prepared)
        edit(index, f"UPDATE receipts SET {column}=?", (value,))
        before = saved(index)
        assert (
            journal.acknowledge(args["source"], attempt, 0, response(attempt)) is None
        )
        assert saved(index) == before

    asyncio.run(run())


@pytest.mark.parametrize(
    "column,value", [("slot", 2), ("slot", -1), ("message_slot", 1)]
)
def test_changed_or_corrupt_part_order_cannot_acknowledge_old_wire(
    tmp_path, column, value
):
    async def run():
        _, index, _, args, prepared, journal = await setup(tmp_path)
        attempt = begin(journal, args, prepared)
        if column == "message_slot":
            edit(index, "UPDATE messages SET slot=10 WHERE slot=0")
        else:
            edit(index, "UPDATE parts SET slot=? WHERE slot=1", (value,))
        before = saved(index)
        if value < 0:
            with pytest.raises(OpenCodeIndexError):
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
        else:
            assert (
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
                is None
            )
        assert saved(index) == before

    asyncio.run(run())


def test_forged_plan_or_stale_ledger_is_not_accepted_as_new_intent(tmp_path):
    async def run():
        _, index, _, args, value, journal = await setup(tmp_path)
        changed = replace(
            value,
            items=tuple(
                replace(item, revision=item.revision + 1) for item in value.items
            ),
            revision=value.revision + 1,
        )
        with pytest.raises(OpenCodeIndexError) as caught:
            begin(journal, args, changed)
        assert caught.value.reason == "layout" and saved(index) == []
        with pytest.raises(OpenCodeProtocolError):
            begin(journal, args, value, message="msg_two")
        assert saved(index) == []

    asyncio.run(run())


def test_multiple_bounded_requests_are_consumed_separately_and_release_memory(tmp_path):
    async def run():
        _, index, ledger, args, _, journal = await setup(tmp_path)
        value = prepare(
            ledger,
            args,
            projection(
                args, [{"type": "text", "text": "中文" * 9000} for _ in range(22)]
            ),
        )
        attempt = begin(journal, args, value)
        assert len(attempt.batches) >= 2
        for i in range(len(attempt.batches)):
            assert journal.acknowledge(
                args["source"], attempt, i, response(attempt, i)
            ) == set(range(len(attempt.batches[i].units)))
            assert (journal._active is None) == (i == len(attempt.batches) - 1)
        assert all(row["pending_revision"] is None for row in saved(index))
        assert journal._consumed == set()

    asyncio.run(run())


def test_hidden_and_partial_facts_do_not_claim_native_completeness(tmp_path):
    async def run():
        _, index, ledger, args, value, journal = await setup(tmp_path)
        first = begin(journal, args, value)
        journal.acknowledge(args["source"], first, 0, response(first))
        hidden = prepare(ledger, args, projection(args))
        assert hidden.tombstone_count == 1
        hidden_attempt = begin(journal, args, hidden)
        journal.acknowledge(args["source"], hidden_attempt, 0, response(hidden_attempt))
        partial = prepare(ledger, args, projection(args, [{"type": "unsupported"}]))
        assert partial.representation_complete is False
        partial_attempt = begin(journal, args, partial)
        assert all(
            not unit["params"]["complete"]
            for unit in partial_attempt.batches[0].notifications()
        )
        journal.acknowledge(
            args["source"], partial_attempt, 0, response(partial_attempt)
        )
        assert len(saved(index)) == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "point",
    [
        "CREATE TABLE receipts",
        "UPDATE header SET version=3",
        "PRAGMA user_version=3",
        "CREATE TABLE layouts",
        "CREATE TABLE presence",
        "UPDATE header SET version=4",
        "PRAGMA user_version=4",
        "commit",
    ],
)
def test_valid_v2_migration_is_atomic_preserves_parts_and_restarts(
    tmp_path, monkeypatch, point
):
    async def run():
        kv, index, _, args, value, _ = await setup(tmp_path)
        edit(index, "DROP TABLE presence")
        edit(index, "DROP TABLE layouts")
        edit(index, "DROP TABLE receipts")
        edit(index, "UPDATE header SET version=2")
        edit(index, "PRAGMA user_version=2")
        binding = kv.get(INDEX_BINDING_KEY)
        original = index._connect

        class Fault:
            def __init__(self):
                self.conn = original()

            def execute(self, statement, *params):
                result = self.conn.execute(statement, *params)
                if statement.startswith(point):
                    raise sqlite3.OperationalError("synthetic-secret")
                return result

            def __enter__(self):
                return self

            def __exit__(self, kind, value, tb):
                if kind is None and point == "commit":
                    self.conn.rollback()
                    raise sqlite3.OperationalError("synthetic-secret")
                return self.conn.__exit__(kind, value, tb)

            def close(self):
                self.conn.close()

        monkeypatch.setattr(index, "_connect", Fault)
        with pytest.raises(OpenCodeIndexError):
            index.initialize(args["source"])
        assert kv.get(INDEX_BINDING_KEY) == binding
        with closing(sqlite3.connect(index.path)) as conn:
            assert conn.execute("SELECT version FROM header").fetchone()[0] == 2
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            assert (
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE name='receipts'"
                ).fetchone()
                is None
            )
        monkeypatch.setattr(index, "_connect", original)
        args["source"] = await args["identity"].calibrate(TARGET, never_fetch)
        reopened = TimelineIndex(kv, args["identity"], index.path)
        reopened.initialize(args["source"])
        assert kv.get(INDEX_BINDING_KEY) == binding
        journal = TimelineReceiptJournal(reopened, runtime_id=args["runtime_id"])
        attempt = begin(journal, args, value)
        assert journal.acknowledge(args["source"], attempt, 0, response(attempt)) == {0}

    asyncio.run(run())


@pytest.mark.parametrize("point", ["prepare_full", "ack_commit"])
def test_storage_failure_rolls_back_all_rows_and_floor(tmp_path, monkeypatch, point):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path)
        attempt = begin(journal, args, value) if point == "ack_commit" else None
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        original = index._connect

        class Fault:
            def __init__(self):
                self.conn = original()

            def execute(self, *params):
                return self.conn.execute(*params)

            def executemany(self, statement, params):
                result = self.conn.executemany(statement, params)
                if point == "prepare_full":
                    error = sqlite3.OperationalError("synthetic-secret")
                    error.sqlite_errorcode = sqlite3.SQLITE_FULL
                    raise error
                return result

            def __enter__(self):
                return self

            def __exit__(self, kind, value, tb):
                if kind is None and point == "ack_commit":
                    self.conn.rollback()
                    raise sqlite3.OperationalError("synthetic-secret")
                return self.conn.__exit__(kind, value, tb)

            def close(self):
                self.conn.close()

        monkeypatch.setattr(index, "_connect", Fault)
        with pytest.raises(OpenCodeIndexError) as caught:
            if point == "prepare_full":
                begin(journal, args, value)
            else:
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
        assert caught.value.reason == (
            "capacity" if point == "prepare_full" else "storage"
        )
        assert (
            "synthetic-secret" not in str(caught.value)
            and caught.value.__context__ is None
        )
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


def test_actual_sqlite_page_cap_rolls_back_all_intents_and_allows_bounded_retry(
    tmp_path,
):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path, count=205)
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        size = index.path.stat().st_size
        index.limits = IndexLimits(max_main_bytes=size + 4096)
        with pytest.raises(OpenCodeIndexError) as caught:
            begin(journal, args, value)
        assert caught.value.reason == "capacity"
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        assert index.path.stat().st_size <= size + 4096 and journal._active is None
        index.limits = IndexLimits(max_main_bytes=size + 256 * 1024)
        attempt = begin(journal, args, value)
        assert journal.acknowledge(args["source"], attempt, 0, response(attempt)) == {
            0,
            1,
            2,
        }

    asyncio.run(run())


def test_accepted_fact_rollback_below_kv_floor_is_not_silently_recovered(tmp_path):
    async def run():
        kv, index, _, args, value, journal = await setup(tmp_path)
        attempt = begin(journal, args, value)
        snapshot = tmp_path / "before-ack.sqlite"
        copyfile(index.path, snapshot)
        journal.acknowledge(args["source"], attempt, 0, response(attempt))
        binding = kv.get(INDEX_BINDING_KEY)
        copyfile(snapshot, index.path)  # Only this isolated test's exact database.
        before = saved(index)
        with pytest.raises(OpenCodeIndexError) as caught:
            TimelineIndex(kv, args["identity"], index.path).initialize(args["source"])
        assert caught.value.reason == "storage"
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())
