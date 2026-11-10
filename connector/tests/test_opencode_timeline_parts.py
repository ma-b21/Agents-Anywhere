from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace

import pytest
from test_opencode_identity import TARGET, challenge, never_fetch
from test_opencode_timeline import tool
from test_opencode_timeline_index import edit, layout
from test_opencode_timeline_index import setup as index_setup

from connector.runtimes.opencode import timeline_parts as module
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityError, SourceTarget
from connector.runtimes.opencode.timeline import project_native_message
from connector.runtimes.opencode.timeline_index import (
    INDEX_BINDING_KEY,
    MESSAGE_SLOT_WIDTH,
    IndexLimits,
    OpenCodeIndexError,
    TimelineIndex,
)
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY


async def setup(tmp_path, *, limits=None):
    kv, identity, source, index = await index_setup(tmp_path, limits=limits)
    layout(index, source, ["msg_one", "msg_two"])
    args = {
        "identity": identity,
        "source": source,
        "native_session_id": "ses_one",
        "runtime_id": "rti_parts",
    }
    return kv, index, PartLedger(index, runtime_id="rti_parts"), args


def projection(args, parts=(), *, message="msg_one"):
    return project_native_message(
        {
            "id": message,
            "type": "assistant",
            "time": {"created": 1},
            "content": list(parts),
        },
        **args,
        first_order_seq=0,
        revision=1,
    )


def prepare(ledger, args, value, *, message="msg_one"):
    return ledger.prepare_message(args["source"], "ses_one", message, value)


def saved(index):
    with closing(sqlite3.connect(index.path)) as conn:
        return conn.execute(
            "SELECT * FROM parts ORDER BY session,native,slot"
        ).fetchall()


def test_growth_retains_old_message_and_part_slots(tmp_path):
    async def run():
        _, index, ledger, args = await setup(tmp_path)
        original = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        later = prepare(
            ledger,
            args,
            projection(args, [{"type": "text", "text": "Later"}], message="msg_two"),
            message="msg_two",
        )
        grown = prepare(
            ledger,
            args,
            projection(args, [tool(tool_id="tool_a"), {"type": "text", "text": "New"}]),
        )
        assert [item.order_seq for item in original.items] == [0, 1]
        assert [item.order_seq for item in later.items] == [
            MESSAGE_SLOT_WIDTH,
            MESSAGE_SLOT_WIDTH + 1,
        ]
        assert [item.order_seq for item in grown.items] == [0, 1, 2]
        assert original.items[1].id == grown.items[1].id
        assert original.revision < later.revision < grown.revision
        assert len(saved(index)) == 5
        assert grown.canonical_bytes == len(
            json.dumps(
                [asdict(item) for item in grown.items],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        )

    asyncio.run(run())


def test_removed_part_repeated_tombstone_and_return_use_original_id_and_slot(tmp_path):
    async def run():
        _, index, ledger, args = await setup(tmp_path)
        original = prepare(
            ledger,
            args,
            projection(args, [tool(tool_id="tool_a"), tool(tool_id="tool_b")]),
        )
        removed = prepare(ledger, args, projection(args, [tool(tool_id="tool_b")]))
        assert removed.tombstone_count == 1 and len(removed.items) == 3
        hidden = removed.items[1]
        assert hidden.id == original.items[1].id and hidden.order_seq == 1
        assert (
            hidden.content[PROJECTION_CONTENT_KEY]["hidden"]
            and hidden.content["text"] == ""
        )
        assert (
            hidden.type == "system"
            and hidden.status == "done"
            and hidden.source["itemType"] == "removed"
        )
        again = prepare(ledger, args, projection(args, [tool(tool_id="tool_b")]))
        assert again.tombstone_count == 1 and again.items[1].id == hidden.id
        assert (
            again.items[1].content_hash == hidden.content_hash
            and again.revision > removed.revision
        )
        returned = prepare(
            ledger,
            args,
            projection(args, [tool(tool_id="tool_a"), tool(tool_id="tool_b")]),
        )
        assert returned.tombstone_count == 0 and returned.items[1].id == hidden.id
        assert returned.items[1].order_seq == 1 and returned.items[1].type == "tool"
        assert not returned.items[1].content[PROJECTION_CONTENT_KEY]["hidden"]
        assert len(saved(index)) == 3

    asyncio.run(run())


def test_partial_missing_does_not_hide_or_erase_saved_part(tmp_path):
    async def run():
        _, index, ledger, args = await setup(tmp_path)
        prepare(
            ledger,
            args,
            projection(args, [tool(tool_id="tool_a"), tool(tool_id="tool_b")]),
        )
        before = saved(index)
        value = replace(projection(args, [tool(tool_id="tool_a")]), complete=False)
        result = prepare(ledger, args, value)
        assert not result.representation_complete and result.tombstone_count == 0
        assert len(result.items) == 2
        assert saved(index)[2] == before[2]
        unknown = projection(args, [{"type": "unsupported"}])
        assert not unknown.complete
        result = prepare(ledger, args, unknown)
        assert result.tombstone_count == 0 and len(saved(index)) == 3

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "reorder",
        "middle",
        "duplicate",
        "missing_root",
        "wrong_message",
        "complete_bool",
        "partial_as_complete",
        "duplicate_order",
    ],
)
def test_invalid_projection_or_layout_is_atomic(tmp_path, kind):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        prepare(
            ledger,
            args,
            projection(args, [tool(tool_id="tool_a"), tool(tool_id="tool_b")]),
        )
        value = projection(args, [tool(tool_id="tool_a"), tool(tool_id="tool_b")])
        if kind == "reorder":
            value = projection(args, [tool(tool_id="tool_b"), tool(tool_id="tool_a")])
        elif kind == "middle":
            value = projection(
                args,
                [
                    tool(tool_id="tool_a"),
                    tool(tool_id="tool_new"),
                    tool(tool_id="tool_b"),
                ],
            )
        elif kind == "duplicate":
            value = replace(value, items=value.items + (value.items[1],))
        elif kind == "missing_root":
            value = replace(value, items=value.items[1:])
        elif kind == "wrong_message":
            value = projection(args, message="msg_two")
        elif kind == "complete_bool":
            value = replace(value, complete=1)
        elif kind == "partial_as_complete":
            value = replace(projection(args, [{"type": "unsupported"}]), complete=True)
        else:
            value = replace(
                value,
                items=(
                    value.items[0],
                    replace(value.items[1], order_seq=value.items[0].order_seq),
                ),
            )
        before, binding = saved(index), copy.deepcopy(kv.get(INDEX_BINDING_KEY))
        with pytest.raises((OpenCodeProtocolError, OpenCodeIndexError)):
            prepare(ledger, args, value)
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


def test_restart_republishes_unchanged_digest_with_higher_revision(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, [tool(tool_id="tool_a")])
        first = prepare(ledger, args, value)
        digest = [row[4] for row in saved(index)]
        restarted = TimelineIndex(kv, args["identity"], index.path)
        restarted.initialize(args["source"])
        second = prepare(PartLedger(restarted, runtime_id="rti_parts"), args, value)
        assert len(second.items) == 2 and second.revision > first.revision
        assert [row[4] for row in saved(index)] == digest
        assert [item.id for item in second.items] == [item.id for item in first.items]

    asyncio.run(run())


def test_part_capacity_existing_updates_and_tombstones_remain_usable(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path, limits=IndexLimits(max_parts=2))
        prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            prepare(ledger, args, projection(args, [tool(tool_id="tool_b")]))
        assert caught.value.reason == "capacity"
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        assert prepare(ledger, args, projection(args)).tombstone_count == 1
        assert len(saved(index)) == 2
        assert (
            prepare(
                ledger, args, projection(args, [tool(tool_id="tool_a")])
            ).tombstone_count
            == 0
        )

    asyncio.run(run())


def test_cumulative_slot_capacity_does_not_reuse_or_hide_on_failure(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        edit(index, "UPDATE parts SET slot=? WHERE slot=1", (MESSAGE_SLOT_WIDTH - 1,))
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            prepare(ledger, args, projection(args, [tool(tool_id="tool_b")]))
        assert caught.value.reason == "capacity"
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        result = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        assert result.items[1].order_seq == MESSAGE_SLOT_WIDTH - 1

    asyncio.run(run())


def test_prepared_total_budget_includes_missing_part_tombstones(tmp_path, monkeypatch):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        root_only = projection(args)
        # Root alone fits; adding the saved missing-part tombstone must fail
        # atomically, rather than return an unbounded Prepared tuple.
        baseline = prepare(ledger, args, replace(root_only, complete=False))
        monkeypatch.setattr(
            module, "MAX_PROJECTED_MESSAGE_BYTES", baseline.canonical_bytes + 5
        )
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            prepare(ledger, args, root_only)
        assert caught.value.reason == "capacity"
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


def test_db_ahead_kv_failure_requires_recalibration_and_never_loses_tombstone(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        floor = kv.get(INDEX_BINDING_KEY)["revisionFloor"]
        kv.set_error = True
        with pytest.raises(OpenCodeIndexError):
            prepare(ledger, args, projection(args))
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == floor
        assert saved(index)[1][-1] == 1
        kv.set_error = False
        args["source"] = await args["identity"].calibrate(TARGET, never_fetch)
        restarted = TimelineIndex(kv, args["identity"], index.path)
        restarted.initialize(args["source"])
        result = prepare(
            PartLedger(restarted, runtime_id="rti_parts"), args, projection(args)
        )
        assert result.tombstone_count == 1 and result.revision > floor + 1

    asyncio.run(run())


def test_only_hashes_and_projection_facts_are_persisted(tmp_path):
    async def run():
        _, index, ledger, args = await setup(tmp_path)
        prepare(ledger, args, projection(args, [tool(tool_id="tool_super_private")]))
        raw = index.path.read_bytes()
        assert b"tool_super_private" not in raw and b"Tool output" not in raw
        assert b"msg_one" not in raw and b"ses_one" not in raw
        assert saved(index)

    asyncio.run(run())


def test_new_source_requires_explicit_rotation_and_does_not_inherit_parts(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        original = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        target = SourceTarget(
            "new-source", ("new", 3, "http://127.0.0.1:43212", "2.2.5")
        )
        request = await challenge(args["identity"], target)
        fresh = await args["identity"].calibrate(
            target, never_fetch, decision="new", confirmation=request.challenge_token
        )
        updated = {**args, "source": fresh}
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError):
            prepare(ledger, updated, projection(updated))
        with pytest.raises(SourceIdentityError):
            prepare(ledger, args, projection(args))
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        index.initialize(fresh)
        assert saved(index) == []
        layout(index, fresh, ["msg_one"])
        result = prepare(ledger, updated, projection(updated, [tool(tool_id="tool_a")]))
        assert result.items[0].id != original.items[0].id
        assert [item.order_seq for item in result.items] == [0, 1]
        assert result.tombstone_count == 0

    asyncio.run(run())


def test_wrong_runtime_is_rejected_without_changing_ledger(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        prepare(ledger, args, projection(args))
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeProtocolError):
            prepare(PartLedger(index, runtime_id="rti_other"), args, projection(args))
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


@pytest.mark.parametrize("slot", [-1, 0.5, "bad", 2_147_483_647])
def test_hot_message_slot_corruption_fences_before_order_calculation(tmp_path, slot):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args)
        prepare(ledger, args, value)
        edit(index, "UPDATE messages SET slot=? WHERE slot=0", (slot,))
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            prepare(ledger, args, value)
        assert caught.value.reason == "storage"
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        with pytest.raises(SourceIdentityError):
            args["identity"].assert_current(args["source"])

    asyncio.run(run())


@pytest.mark.parametrize(
    "corrupt", ["hash", "digest", "slot", "revision", "hidden", "root", "fk"]
)
def test_part_corruption_fences_reopen(tmp_path, corrupt):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        statements = {
            "hash": "UPDATE parts SET item='bad' WHERE slot=1",
            "digest": "UPDATE parts SET digest='bad' WHERE slot=1",
            "slot": "UPDATE parts SET slot=-1 WHERE slot=1",
            "revision": "UPDATE parts SET revision=0 WHERE slot=1",
            "hidden": "UPDATE parts SET hidden=2 WHERE slot=1",
            "root": "DELETE FROM parts WHERE slot=0",
            "fk": "UPDATE parts SET native='foreign'",
        }
        edit(index, statements[corrupt])
        with pytest.raises(OpenCodeIndexError) as caught:
            TimelineIndex(kv, args["identity"], index.path).initialize(args["source"])
        assert caught.value.reason == "storage"

    asyncio.run(run())


def downgrade_fixture(index):
    with closing(sqlite3.connect(index.path)) as conn, conn:
        conn.execute("DROP TABLE presence")
        conn.execute("DROP TABLE layouts")
        conn.execute("DROP TABLE receipts")
        conn.execute("DROP TABLE parts")
        conn.execute("UPDATE header SET version=1")
        conn.execute("PRAGMA user_version=1")


def test_valid_v1_migrates_preserving_incarnation_slots_floor_and_empty_parts(tmp_path):
    async def run():
        kv, index, _, args = await setup(tmp_path)
        before = kv.get(INDEX_BINDING_KEY)
        downgrade_fixture(index)
        reopened = TimelineIndex(kv, args["identity"], index.path)
        reopened.initialize(args["source"])
        assert kv.get(INDEX_BINDING_KEY) == before and before["version"] == 1
        assert (
            reopened.message_slot(args["source"], "ses_one", "msg_two")
            == MESSAGE_SLOT_WIDTH
        )
        assert saved(reopened) == []
        assert (
            prepare(
                PartLedger(reopened, runtime_id="rti_parts"), args, projection(args)
            ).revision
            > before["revisionFloor"]
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "point",
    [
        "CREATE TABLE parts",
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
def test_migration_fault_rolls_back_schema_and_keeps_v1_usable(
    tmp_path, monkeypatch, point
):
    async def run():
        kv, index, _, args = await setup(tmp_path)
        before = kv.get(INDEX_BINDING_KEY)
        downgrade_fixture(index)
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
        assert kv.get(INDEX_BINDING_KEY) == before
        with closing(sqlite3.connect(index.path)) as conn:
            assert conn.execute("SELECT version FROM header").fetchone()[0] == 1
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
            assert (
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE name='parts'"
                ).fetchone()
                is None
            )
        monkeypatch.setattr(index, "_connect", original)
        args["source"] = await args["identity"].calibrate(TARGET, never_fetch)
        recovered = TimelineIndex(kv, args["identity"], index.path)
        recovered.initialize(args["source"])
        assert saved(recovered) == []

    asyncio.run(run())
