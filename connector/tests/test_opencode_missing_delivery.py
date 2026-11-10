from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
from dataclasses import asdict, replace

import pytest
from test_opencode_identity import TARGET, never_fetch
from test_opencode_timeline_index import clean_error, edit, layout
from test_opencode_timeline_missing import HASH
from test_opencode_timeline_parts import prepare, projection
from test_opencode_timeline_parts import setup as parts_setup
from test_opencode_timeline_receipts import response, saved

from connector.runtime_protocol.ingest_receipt import (
    strict_ingest_request,
)
from connector.runtimes.opencode import timeline_batches as batches_module
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.timeline_index import (
    INDEX_BINDING_KEY,
    MESSAGE_SLOT_WIDTH,
    OpenCodeIndexError,
    TimelineIndex,
)
from connector.runtimes.opencode.timeline_missing import MissingMessageLedger
from connector.runtimes.opencode.timeline_missing_delivery import (
    MissingMessageReceiptJournal,
    plan_missing_batches,
)
from connector.runtimes.opencode.timeline_receipts import TimelineReceiptJournal


async def setup(tmp_path, count=2):
    kv, index, ledger, args = await parts_setup(tmp_path)
    native = prepare(
        ledger,
        args,
        projection(
            args, [{"type": "text", "text": "PRIVATE"}] * (min(count, 1025) - 1)
        ),
    )
    if count == MESSAGE_SLOT_WIDTH:
        edit(
            index,
            "INSERT INTO parts VALUES(?,?,?,?,?,?,?)",
            (
                native.session_id,
                HASH,
                hashlib.sha256(b"extra").hexdigest(),
                1025,
                "0" * 64,
                native.revision,
                0,
            ),
        )
    commit = layout(index, args["source"], ["msg_two"])
    index.missing_message_page(args["source"], "ses_one", commit)
    missing = MissingMessageLedger(index, runtime_id=args["runtime_id"])
    value = missing.prepare(args["source"], "ses_one", commit, HASH)
    journal = MissingMessageReceiptJournal(index, runtime_id=args["runtime_id"])
    return kv, index, ledger, args, value, journal, native


def begin(journal, args, value):
    return journal.prepare(args["source"], "ses_one", value)


def plan(value, args):
    return plan_missing_batches(value, **args)


def test_bounded_plan_freezes_only_hash_hidden_items_and_strict_scope(tmp_path):
    async def run():
        _, _, _, args, value, _, _ = await setup(tmp_path, MESSAGE_SLOT_WIDTH)
        batches = plan(value, args)
        assert (
            len(batches) >= 2
            and sum(len(b.payload) for b in batches) <= 4 * 1024 * 1024
        )
        ids = []
        for batch in batches:
            assert len(batch.payload) <= 512 * 1024
            notifications = batch.notifications()
            strict_ingest_request(notifications)
            for unit, refs in zip(notifications, batch.units, strict=True):
                params = unit["params"]
                assert params["complete"] is False and len(refs) <= 100
                assert len(json.dumps(params["items"]).encode()) <= 500 * 1024
                assert all("itemId" not in i["source"] for i in params["items"])
                ids.extend(i["id"] for i in params["items"])
            notifications[0]["params"]["items"].clear()
            assert batch.notifications()[0]["params"]["items"]
            assert b"PRIVATE" not in batch.payload and b"msg_one" not in batch.payload
        assert ids == [i.id for i in value.items]

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "session",
        "hash",
        "generation",
        "incarnation",
        "layout_revision",
        "revision",
        "base",
        "bytes",
        "empty",
        "none",
        "reversed",
        "duplicate",
        "content",
        "flags",
        "native_id",
        "derived",
        "status",
        "item_revision",
        "other_block",
        "content_hash",
        "metadata",
    ],
)
def test_pure_plan_rejects_inconsistent_or_nonempty_hidden_shapes(tmp_path, kind):
    async def run():
        _, _, _, args, value, _, _ = await setup(tmp_path)
        changes = {
            "session": {"session_id": "bad"},
            "hash": {"native_message_hash": "msg_one"},
            "generation": {"generation": "bad"},
            "incarnation": {"incarnation": "bad"},
            "layout_revision": {"layout_revision": value.layout_revision + 1},
            "revision": {"revision": True},
            "base": {"first_order_seq": 1},
            "bytes": {"canonical_bytes": value.canonical_bytes + 1},
            "empty": {"items": ()},
            "reversed": {"items": tuple(reversed(value.items))},
            "duplicate": {"items": (value.items[0], value.items[0])},
        }
        if kind == "none":
            value = None
        elif kind in changes:
            value = replace(value, **changes[kind])
        else:
            item = copy.deepcopy(value.items[0])
            if kind == "content":
                item = replace(item, content={**item.content, "text": "PRIVATE"})
            elif kind == "flags":
                item.content["opencodeProjection"]["hidden"] = 1
            elif kind == "native_id":
                item.source["itemId"] = None
            elif kind == "derived":
                item.source["derivedKey"] = "[]"
            elif kind == "status":
                item = replace(item, status="failed")
            elif kind == "item_revision":
                item = replace(item, revision=True)
            elif kind == "other_block":
                item = replace(item, order_seq=MESSAGE_SLOT_WIDTH)
            elif kind == "metadata":
                item = replace(item, metadata={"native": "PRIVATE"})
            else:
                item = replace(item, content_hash="sha256:" + "0" * 64)
            value = replace(value, items=(item, *value.items[1:]))
        with pytest.raises(OpenCodeProtocolError):
            plan(value, args)

    asyncio.run(run())


def test_plan_cannot_claim_authority_from_copied_layout(tmp_path):
    async def run():
        kv, index, _, args, value, journal, _ = await setup(tmp_path)
        forged = replace(value, layout=replace(value.layout))
        assert plan(forged, args)  # Shape-only; not an index authority claim.
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeIndexError) as caught:
            begin(journal, args, forged)
        clean_error(caught.value, "layout")
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


def test_shape_valid_subset_is_not_a_complete_ledger_authority(tmp_path):
    async def run():
        _, index, _, args, value, journal, _ = await setup(tmp_path, 3)
        items = (value.items[0], value.items[-1])
        subset = replace(
            value,
            items=items,
            canonical_bytes=len(
                json.dumps(
                    [asdict(i) for i in items],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ),
        )
        assert plan(subset, args)
        before = saved(index)
        with pytest.raises(OpenCodeIndexError) as caught:
            begin(journal, args, subset)
        clean_error(caught.value, "layout")
        assert saved(index) == before

    asyncio.run(run())


def test_full_ack_preserves_local_part_revision_and_no_payload_persistence(tmp_path):
    async def run():
        kv, index, _, args, value, journal, _ = await setup(tmp_path)
        floor = kv.get(INDEX_BINDING_KEY)["revisionFloor"]
        attempt = begin(journal, args, value)
        assert attempt is journal._active and attempt.layout is value.layout
        assert all(row["accepted_revision"] is None for row in saved(index))
        assert journal.acknowledge(args["source"], attempt, 0, response(attempt)) == {0}
        assert {r["accepted_revision"] for r in saved(index)} == {value.revision}
        assert all(r["attempt"] is None for r in saved(index))
        assert (
            journal._active is None
            and kv.get(INDEX_BINDING_KEY)["revisionFloor"] == floor + 2
        )
        assert (
            b"notifications" not in index.path.read_bytes()
            and "PRIVATE" not in repr(attempt)
        )

    asyncio.run(run())


def test_partial_ack_accepts_only_units_consumes_once_and_retains_other_intents(
    tmp_path,
):
    async def run():
        _, index, _, args, value, journal, _ = await setup(tmp_path, 206)
        attempt = begin(journal, args, value)
        assert [len(i) for i in attempt.batches[0].units] == [100, 100, 6]
        assert journal.acknowledge(
            args["source"], attempt, 0, response(attempt, accepted={0, 2})
        ) == {0, 2}
        rows = saved(index)
        assert sum(r["accepted_revision"] == value.revision for r in rows) == 106
        assert sum(r["pending_revision"] == value.revision for r in rows) == 100
        assert (
            journal.acknowledge(args["source"], attempt, 0, response(attempt)) is None
        )
        assert saved(index) == rows

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "new_scan",
        "new_layout",
        "initialize",
        "new_prepare",
        "restore",
        "new_native_intent",
        "copy",
        "source",
    ],
)
def test_stale_missing_ack_never_clears_new_pending(tmp_path, kind):
    async def run():
        kv, index, ledger, args, value, journal, _ = await setup(tmp_path)
        attempt = begin(journal, args, value)
        source_error = False
        if kind == "new_scan":
            index.begin_layout(args["source"], "ses_one")
        elif kind == "new_layout":
            layout(index, args["source"], ["msg_two"])
        elif kind == "initialize":
            index.initialize(args["source"])
        elif kind == "new_prepare":
            begin(journal, args, value)
        elif kind in {"restore", "new_native_intent"}:
            # Even without replacing the layout capability, a native parts
            # update makes the older complete missing-part set stale.
            restored = prepare(
                ledger, args, projection(args, [{"type": "text", "text": "RETURNED"}])
            )
            if kind == "new_native_intent":
                TimelineReceiptJournal(
                    index, runtime_id=args["runtime_id"]
                ).prepare_message(args["source"], "ses_one", "msg_one", restored)
        elif kind == "copy":
            attempt = replace(attempt)
        else:
            args["identity"].fence()
            source_error = True
        rows, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        if source_error:
            with pytest.raises(SourceIdentityError):
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
        else:
            assert (
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
                is None
            )
        assert saved(index) == rows and kv.get(INDEX_BINDING_KEY) == binding

    asyncio.run(run())


def test_missing_intent_supersedes_native_intent_without_losing_old_accepted_fact(
    tmp_path,
):
    async def run():
        _, index, ledger, args = await parts_setup(tmp_path)
        native = prepare(
            ledger, args, projection(args, [{"type": "text", "text": "FIRST"}])
        )
        native_journal = TimelineReceiptJournal(index, runtime_id=args["runtime_id"])
        accepted = native_journal.prepare_message(
            args["source"], "ses_one", "msg_one", native
        )
        native_journal.acknowledge(args["source"], accepted, 0, response(accepted))
        old = native_journal.prepare_message(
            args["source"], "ses_one", "msg_one", native
        )
        commit = layout(index, args["source"], ["msg_two"])
        value = MissingMessageLedger(index, runtime_id=args["runtime_id"]).prepare(
            args["source"], "ses_one", commit, HASH
        )
        missing_journal = MissingMessageReceiptJournal(
            index, runtime_id=args["runtime_id"]
        )
        attempt = begin(missing_journal, args, value)
        rows = saved(index)
        assert {r["accepted_revision"] for r in rows} == {native.revision}
        assert {r["attempt"] for r in rows} == {attempt.token}
        assert native_journal.acknowledge(args["source"], old, 0, response(old)) is None
        assert saved(index) == rows
        assert missing_journal.acknowledge(
            args["source"], attempt, 0, response(attempt)
        ) == {0}

    asyncio.run(run())


def test_other_missing_owner_cannot_ack_superseding_same_revision_intent(tmp_path):
    async def run():
        _, index, _, args, value, journal, _ = await setup(tmp_path)
        old = begin(journal, args, value)
        other = MissingMessageReceiptJournal(index, runtime_id=args["runtime_id"])
        new = begin(other, args, value)
        rows = saved(index)
        assert journal.acknowledge(args["source"], old, 0, response(old)) is None
        assert saved(index) == rows and other._active is new

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["missing_middle", "extra_part", "native_change_other_batch"]
)
def test_complete_saved_set_rechecked_not_just_current_ack_batch(tmp_path, kind):
    async def run():
        _, index, _, args, value, journal, _ = await setup(tmp_path, MESSAGE_SLOT_WIDTH)
        attempt = begin(journal, args, value)
        if kind == "missing_middle":
            # sqlite3 edit helper defaults to FK checks off for corruption probes.
            edit(index, "DELETE FROM parts WHERE slot=101")
        elif kind == "extra_part":
            # Cannot add a 1027th valid slot. A different valid item replaces
            # one slot while preserving count, exercising exact ID comparison.
            edit(index, "UPDATE parts SET item=? WHERE slot=101", ("f" * 64,))
        else:
            revision = index.reserve_revision(args["source"])
            edit(
                index,
                "UPDATE parts SET revision=?,digest=? WHERE slot=1025",
                (revision, "b" * 64),
            )
        rows = saved(index)
        assert (
            journal.acknowledge(args["source"], attempt, 0, response(attempt)) is None
        )
        assert saved(index) == rows

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["bad_index", "bad_method", "bad_bool", "bad_tail", "wrong_length"]
)
def test_bad_receipt_tail_is_atomic_and_abandons_attempt(tmp_path, kind):
    async def run():
        kv, index, _, args, value, journal, _ = await setup(tmp_path, 206)
        attempt = begin(journal, args, value)
        receipts = list(response(attempt))
        if kind == "wrong_length":
            receipts.pop()
        else:
            changes = {
                "bad_index": {"index": True},
                "bad_method": {"method": "notice.upsert"},
                "bad_bool": {"accepted": 1},
                "bad_tail": {"rejection_code": "secret/path"},
            }
            receipts[-1] = replace(receipts[-1], **changes[kind])
        before, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        with pytest.raises(OpenCodeProtocolError):
            journal.acknowledge(args["source"], attempt, 0, tuple(receipts))
        assert saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        assert journal._active is None

    asyncio.run(run())


@pytest.mark.parametrize("point", ["prepare", "ack"])
def test_db_ahead_kv_gap_never_restores_active_attempt_or_payload(tmp_path, point):
    async def run():
        kv, index, _, args, value, journal, _ = await setup(tmp_path)
        attempt = begin(journal, args, value) if point == "ack" else None
        binding = kv.get(INDEX_BINDING_KEY)
        kv.set_error = True
        with pytest.raises(OpenCodeIndexError):
            if point == "prepare":
                begin(journal, args, value)
            else:
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
        assert journal._active is None and kv.get(INDEX_BINDING_KEY) == binding
        kv.set_error = False
        source = await args["identity"].calibrate(TARGET, never_fetch)
        fresh = TimelineIndex(kv, args["identity"], index.path)
        fresh.initialize(source)
        assert (
            kv.get(INDEX_BINDING_KEY)["revisionFloor"] == binding["revisionFloor"] + 1
        )
        assert (
            MissingMessageReceiptJournal(
                fresh, runtime_id=args["runtime_id"]
            ).acknowledge(source, attempt, 0, ())
            is None
        )

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["prepare", "ack"])
@pytest.mark.parametrize("point", ["write", "commit"])
def test_receipt_transaction_failure_is_atomic_and_releases_owned_attempt(
    tmp_path, monkeypatch, operation, point
):
    async def run():
        kv, index, _, args, value, journal, _ = await setup(tmp_path)
        attempt = begin(journal, args, value) if operation == "ack" else None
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
                if point == "write" and statement.startswith(
                    ("INSERT INTO receipts", "UPDATE receipts")
                ):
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

        monkeypatch.setattr(index, "_connect", Fault)
        with pytest.raises(OpenCodeIndexError) as caught:
            if operation == "prepare":
                begin(journal, args, value)
            else:
                journal.acknowledge(args["source"], attempt, 0, response(attempt))
        clean_error(caught.value)
        assert hit and saved(index) == before and kv.get(INDEX_BINDING_KEY) == binding
        assert journal._active is None

    asyncio.run(run())


def test_all_rejected_is_empty_not_stale_and_does_not_advance_floor(tmp_path):
    async def run():
        kv, index, _, args, value, journal, _ = await setup(tmp_path)
        attempt = begin(journal, args, value)
        rows, binding = saved(index), kv.get(INDEX_BINDING_KEY)
        assert (
            journal.acknowledge(
                args["source"], attempt, 0, response(attempt, accepted=set())
            )
            == frozenset()
        )
        assert saved(index) == rows and kv.get(INDEX_BINDING_KEY) == binding
        assert (
            journal.acknowledge(args["source"], attempt, 0, response(attempt)) is None
        )

    asyncio.run(run())


def test_real_multi_batch_ack_and_plan_cap_refusal(tmp_path, monkeypatch):
    async def run():
        _, index, _, args, value, journal, _ = await setup(tmp_path, MESSAGE_SLOT_WIDTH)
        attempt = begin(journal, args, value)
        for i in range(len(attempt.batches)):
            assert journal.acknowledge(
                args["source"], attempt, i, response(attempt, batch=i)
            ) == set(range(len(attempt.batches[i].units)))
        assert all(r["accepted_revision"] == value.revision for r in saved(index))
        monkeypatch.setattr(batches_module, "MAX_PLAN_BYTES", 1)
        with pytest.raises(OpenCodeProtocolError):
            plan(value, args)

    asyncio.run(run())
