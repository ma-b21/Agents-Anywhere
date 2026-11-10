from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace

import pytest
from test_opencode_identity import TARGET, never_fetch
from test_opencode_timeline_index import clean_error, edit, layout
from test_opencode_timeline_parts import prepare, projection, saved, setup
from test_opencode_timeline_receipts import saved as saved_receipts
from test_opencode_timeline_receipts import setup as receipt_setup

from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import MAX_SAFE_INTEGER, SourceIdentityError
from connector.runtimes.opencode.timeline_batches import plan_message_batches
from connector.runtimes.opencode.timeline_index import (
    INDEX_BINDING_KEY,
    MAX_ORDER_SEQ,
    MESSAGE_SLOT_WIDTH,
    OpenCodeIndexError,
    TimelineIndex,
)
from connector.runtimes.opencode.timeline_missing import MissingMessageLedger
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_receipts import TimelineReceiptJournal
from connector.runtimes.opencode.timeline_wire import (
    PROJECTION_CONTENT_KEY,
    canonical_missing_item,
    canonical_timeline_item,
)
from connector.server.runtime_host import _timeline_item_payload

HASH = hashlib.sha256(b"msg_one").hexdigest()


async def missing_setup(tmp_path):
    kv, index, ledger, args = await setup(tmp_path)
    original = prepare(
        ledger,
        args,
        projection(args, [{"type": "text", "text": "PRIVATE_NATIVE_BODY"}]),
    )
    commit = layout(index, args["source"], ["msg_two"])
    index.missing_message_page(args["source"], "ses_one", commit)
    owner = MissingMessageLedger(index, runtime_id=args["runtime_id"])
    return kv, index, ledger, args, original, commit, owner


def hide(owner, args, commit, native_hash=HASH):
    return owner.prepare(args["source"], "ses_one", commit, native_hash)


def test_hide_all_saved_parts_repeat_and_restore_same_ids_and_slots(tmp_path):
    async def run():
        kv, index, ledger, args, original, commit, owner = await missing_setup(tmp_path)
        hidden = hide(owner, args, commit)
        assert hidden.layout is commit
        assert hidden.session_id == commit.session_id
        assert hidden.generation == commit.generation
        assert hidden.incarnation == commit.incarnation
        assert hidden.layout_revision == commit.revision
        assert hidden.native_message_hash == HASH and hidden.first_order_seq == 0
        assert hidden.revision > commit.revision > original.revision
        assert [(i.id, i.order_seq) for i in hidden.items] == [
            (i.id, i.order_seq) for i in original.items
        ]
        assert all(
            (i.type, i.status, i.role) == ("system", "done", "system")
            and i.content
            == {
                "kind": "runtime",
                "text": "",
                PROJECTION_CONTENT_KEY: {
                    "version": 1,
                    "sourceGeneration": args["source"].generation,
                    "hidden": True,
                    "partial": False,
                },
            }
            for i in hidden.items
        )
        for item in hidden.items:
            assert "itemId" not in item.source
            assert json.loads(item.source["derivedKey"]) == [
                "removedMessage",
                HASH,
                item.id,
            ]
            assert item.source["itemType"] == "removedMessage"
        encoded = json.dumps([asdict(i) for i in hidden.items], ensure_ascii=False)
        assert "msg_one" not in encoded and "PRIVATE_NATIVE_BODY" not in encoded
        assert "PRIVATE_NATIVE_BODY" not in repr(hidden)
        assert hidden.canonical_bytes == len(
            json.dumps(
                [asdict(i) for i in hidden.items],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        )
        again = hide(owner, args, commit)
        assert again.revision > hidden.revision
        assert [i.content_hash for i in hidden.items] == [
            i.content_hash for i in again.items
        ]
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == again.revision
        layout(index, args["source"], ["msg_one", "msg_two"])
        returned = prepare(
            ledger,
            args,
            projection(args, [{"type": "text", "text": "RESTORED"}]),
        )
        assert [(i.id, i.order_seq) for i in returned.items] == [
            (i.id, i.order_seq) for i in original.items
        ]
        assert not returned.items[1].content[PROJECTION_CONTENT_KEY]["hidden"]
        assert returned.revision > again.revision and len(saved(index)) == 2

    asyncio.run(run())


def test_no_saved_parts_returns_none_without_revision_or_fake_root(tmp_path):
    async def run():
        kv, index, _, args = await setup(tmp_path)
        commit = layout(index, args["source"], ["msg_two"])
        floor = copy.deepcopy(kv.get(INDEX_BINDING_KEY))
        assert (
            hide(MissingMessageLedger(index, runtime_id="rti_parts"), args, commit)
            is None
        )
        assert kv.get(INDEX_BINDING_KEY) == floor and saved(index) == []

    asyncio.run(run())


def test_different_message_block_keeps_its_nonzero_base(tmp_path):
    async def run():
        _, index, ledger, args = await setup(tmp_path)
        original = prepare(
            ledger, args, projection(args, message="msg_two"), message="msg_two"
        )
        commit = layout(index, args["source"], ["msg_one"])
        hidden = hide(
            MissingMessageLedger(index, runtime_id="rti_parts"),
            args,
            commit,
            hashlib.sha256(b"msg_two").hexdigest(),
        )
        assert hidden.first_order_seq == MESSAGE_SLOT_WIDTH
        assert [(i.id, i.order_seq) for i in hidden.items] == [
            (i.id, i.order_seq) for i in original.items
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "copy",
        "new_scan",
        "new_index",
        "other_session",
        "none",
        "present",
        "unknown",
        "bad_hash",
    ],
)
def test_no_preparation_without_current_original_absent_scope(tmp_path, kind):
    async def run():
        kv, index, _, args, _, commit, owner = await missing_setup(tmp_path)
        native_hash = HASH
        if kind == "copy":
            commit = replace(commit)
        elif kind == "new_scan":
            index.begin_layout(args["source"], "ses_one")
        elif kind == "new_index":
            fresh = TimelineIndex(kv, args["identity"], index.path)
            fresh.initialize(args["source"])
            owner = MissingMessageLedger(fresh, runtime_id=args["runtime_id"])
        elif kind == "other_session":
            commit = layout(index, args["source"], [], native="ses_other")
        elif kind == "none":
            commit = None
        elif kind == "present":
            native_hash = hashlib.sha256(b"msg_two").hexdigest()
        elif kind == "unknown":
            native_hash = "0" * 64
        else:
            native_hash = "msg_not_a_hash"
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            hide(owner, args, commit, native_hash)
        clean_error(caught.value, "layout")
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE parts SET digest='bad' WHERE slot=1",
        "UPDATE parts SET item='bad' WHERE slot=1",
        "UPDATE parts SET revision=0 WHERE slot=1",
        "UPDATE parts SET hidden=2 WHERE slot=1",
        "UPDATE parts SET slot=1026 WHERE slot=1",
        "DELETE FROM parts WHERE slot=0",
        "UPDATE messages SET slot=-1 WHERE slot=0",
        "UPDATE presence SET layout_revision=0 WHERE present=0",
        "UPDATE presence SET present=NULL WHERE present=0",
        "DELETE FROM presence WHERE present=0",
    ],
)
def test_bad_tail_or_candidate_never_partially_changes_saved_facts(tmp_path, statement):
    async def run():
        kv, index, _, args, _, commit, owner = await missing_setup(tmp_path)
        edit(index, statement)
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            hide(owner, args, commit)
        clean_error(caught.value)
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        with pytest.raises(SourceIdentityError):
            args["identity"].assert_current(args["source"])

    asyncio.run(run())


def test_kv_failure_fences_and_restart_keeps_facts_but_requires_new_layout(tmp_path):
    async def run():
        kv, index, _, args, _, commit, owner = await missing_setup(tmp_path)
        binding = kv.get(INDEX_BINDING_KEY)
        kv.set_error = True
        with pytest.raises(OpenCodeIndexError):
            hide(owner, args, commit)
        assert kv.get(INDEX_BINDING_KEY) == binding
        assert all(row[-1] == 1 for row in saved(index))
        kv.set_error = False
        args["source"] = await args["identity"].calibrate(TARGET, never_fetch)
        fresh = TimelineIndex(kv, args["identity"], index.path)
        fresh.initialize(args["source"])
        assert (
            kv.get(INDEX_BINDING_KEY)["revisionFloor"] == binding["revisionFloor"] + 1
        )
        owner = MissingMessageLedger(fresh, runtime_id=args["runtime_id"])
        with pytest.raises(OpenCodeIndexError) as caught:
            hide(owner, args, commit)
        clean_error(caught.value, "layout")
        fresh_commit = layout(fresh, args["source"], ["msg_two"])
        assert hide(owner, args, fresh_commit).revision > fresh_commit.revision

    asyncio.run(run())


def test_preparation_does_not_modify_pending_or_accepted_receipt_facts(tmp_path):
    async def run():
        _, index, _, args, _, _ = await receipt_setup(tmp_path)
        before = saved_receipts(index)
        commit = layout(index, args["source"], ["msg_two"])
        hidden = hide(
            MissingMessageLedger(index, runtime_id=args["runtime_id"]), args, commit
        )
        assert hidden and saved_receipts(index) == before

    asyncio.run(run())


def test_existing_native_planner_and_journal_reject_new_prepared_type(tmp_path):
    async def run():
        _, index, _, args, _, commit, owner = await missing_setup(tmp_path)
        hidden = hide(owner, args, commit)
        with pytest.raises(OpenCodeProtocolError):
            plan_message_batches(hidden, **args)
        with pytest.raises(OpenCodeProtocolError):
            TimelineReceiptJournal(
                index, runtime_id=args["runtime_id"]
            ).prepare_message(args["source"], "ses_one", "msg_one", hidden)
        with pytest.raises(OpenCodeProtocolError):
            canonical_timeline_item(hidden.items[0], **args)

    asyncio.run(run())


@pytest.mark.parametrize(
    "runtime,kind,explicit_id,expected",
    [
        ("opencode", "removedMessage", False, None),
        ("codex", "removedMessage", False, "fallback"),
        ("claude", "removedMessage", False, "fallback"),
        ("opencode", "message", False, "fallback"),
        ("opencode", "removedMessage", True, "msg_explicit"),
        ("opencode", "removedMessage", "null", "fallback"),
    ],
)
def test_host_omits_native_id_only_for_exact_missing_message_shape(
    tmp_path, runtime, kind, explicit_id, expected
):
    async def run():
        _, _, _, args, _, commit, owner = await missing_setup(tmp_path)
        item = hide(owner, args, commit).items[0]
        changed = {**item.source, "runtime": runtime, "itemType": kind}
        if explicit_id:
            changed["itemId"] = None if explicit_id == "null" else "msg_explicit"
        wire = _timeline_item_payload(replace(item, source=changed))
        if expected is None:
            assert "itemId" not in wire["source"]
        else:
            assert wire["source"]["itemId"] == (
                item.id if expected == "fallback" else expected
            )

    asyncio.run(run())


@pytest.mark.parametrize("over", [False, True])
def test_entire_saved_message_block_is_bounded_without_silent_truncation(
    tmp_path, over
):
    async def run():
        kv, index, _, args, original, commit, owner = await missing_setup(tmp_path)
        # Synthetic owned hash-only rows exercise all durable slots, including
        # historical parts no longer present in the last native projection.
        with closing(sqlite3.connect(index.path)) as conn, conn:
            conn.executemany(
                "INSERT INTO parts VALUES(?,?,?,?,?,?,?)",
                [
                    (
                        commit.session_id,
                        HASH,
                        hashlib.sha256(f"synthetic-{slot}".encode()).hexdigest(),
                        slot,
                        "a" * 64,
                        original.revision,
                        0,
                    )
                    for slot in range(2, MESSAGE_SLOT_WIDTH + int(over))
                ],
            )
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        if over:
            with pytest.raises(OpenCodeIndexError) as caught:
                hide(owner, args, commit)
            clean_error(caught.value)
            assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        else:
            result = hide(owner, args, commit)
            assert len(result.items) == MESSAGE_SLOT_WIDTH
            assert [i.order_seq for i in result.items] == list(
                range(MESSAGE_SLOT_WIDTH)
            )
            assert result.canonical_bytes <= 2 * 1024 * 1024
            assert all(row[-1] == 1 for row in saved(index))

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        {"native_message_hash": "msg_one"},
        {"native_message_hash": None},
        {"item_id": "bad"},
        {"native_session_id": "bad"},
        {"runtime_id": ""},
        {"order_seq": True},
        {"order_seq": -1},
        {"order_seq": MAX_ORDER_SEQ + 1},
        {"revision": True},
        {"revision": 0},
        {"revision": MAX_SAFE_INTEGER + 1},
    ],
)
def test_missing_wire_is_strict_and_never_treats_hash_as_native_id(tmp_path, changes):
    async def run():
        _, _, _, args = await setup(tmp_path)
        kwargs = dict(
            args,
            native_message_hash=HASH,
            order_seq=0,
            revision=1,
            item_id="opencode-item-" + "a" * 64,
        )
        kwargs.update(changes)
        with pytest.raises(OpenCodeProtocolError):
            canonical_missing_item(**kwargs)

    asyncio.run(run())


@pytest.mark.parametrize("point", ["build", "update", "commit"])
def test_build_or_transaction_failure_rolls_back_before_return(
    tmp_path, monkeypatch, point
):
    async def run():
        kv, index, _, args, _, commit, owner = await missing_setup(tmp_path)
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        original = index._connect
        hit = False

        class Fault:
            def __init__(self):
                self.conn = original()

            def execute(self, *params):
                return self.conn.execute(*params)

            def executemany(self, statement, values):
                nonlocal hit
                result = self.conn.executemany(statement, values)
                if statement.startswith("UPDATE parts") and point == "update":
                    hit = True
                    raise sqlite3.OperationalError("synthetic-secret")
                return result

            def __enter__(self):
                return self

            def __exit__(self, kind, value, tb):
                nonlocal hit
                if kind is None and point == "commit":
                    hit = True
                    self.conn.rollback()
                    raise sqlite3.OperationalError("synthetic-secret")
                return self.conn.__exit__(kind, value, tb)

            def close(self):
                self.conn.close()

        if point == "build":
            original_add = PartLedger._add

            def fail_tail(items, item, size):
                nonlocal hit
                if items:
                    hit = True
                    raise OpenCodeIndexError("capacity")
                return original_add(items, item, size)

            monkeypatch.setattr(PartLedger, "_add", fail_tail)
        else:
            monkeypatch.setattr(index, "_connect", Fault)
        with pytest.raises(OpenCodeIndexError) as caught:
            hide(owner, args, commit)
        clean_error(caught.value, "capacity" if point == "build" else "storage")
        assert hit and saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())
