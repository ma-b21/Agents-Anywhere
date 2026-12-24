from __future__ import annotations

import asyncio
import copy
import hashlib
import itertools
import sqlite3
import uuid
from contextlib import closing
from dataclasses import replace

import pytest
from test_opencode_identity import TARGET, MemoryKV, admitted, challenge, never_fetch

from connector.core.json_kv import JsonKeyValueStore
from connector.runtimes.opencode import timeline_index as module
from connector.runtimes.opencode.identity import (
    MAX_SAFE_INTEGER,
    SourceIdentityError,
    SourceTarget,
)
from connector.runtimes.opencode.timeline_index import (
    INDEX_BINDING_KEY,
    MAX_ORDER_SEQ,
    MESSAGE_SLOT_WIDTH,
    IndexLimits,
    LayoutScan,
    OpenCodeIndexError,
    TimelineIndex,
)


async def setup(tmp_path, *, kv=None, limits=None):
    kv = kv or MemoryKV()
    identity, source, _ = await admitted(kv)
    index = TimelineIndex(kv, identity, tmp_path / "索引.sqlite", limits=limits)
    index.initialize(source)
    return kv, identity, source, index


def layout(index, source, ids, native="ses_one"):
    scan = index.begin_layout(source, native)
    for offset in range(0, len(ids), 100):
        index.append_layout_page(source, scan, ids[offset : offset + 100])
    return index.finish_layout(source, scan, complete=True)


def test_recent_suffix_survives_restart_and_full_backfill_preserves_order(tmp_path):
    async def run():
        kv, identity, source, index = await setup(tmp_path)
        scan = index.begin_layout(source, "ses_one")
        assert index.reserve_recent(source, scan, ["msg_c", "msg_d"])
        positions = {
            mid: index.message_slot(source, "ses_one", mid)
            for mid in ("msg_c", "msg_d")
        }
        assert not index._layouts
        reopened = TimelineIndex(kv, identity, index.path)
        reopened.initialize(source)
        again = reopened.begin_layout(source, "ses_one")
        assert not reopened.reserve_recent(source, again, ["msg_x", "msg_y"])
        assert not reopened.reserve_recent(source, again, ["msg_d", "msg_c"])
        assert not reopened.reserve_recent(source, again, ["msg_c", "msg_e"])
        assert reopened.reserve_recent(source, again, ["msg_d", "msg_e"])
        ids = ["msg_a", "msg_b", "msg_c", "msg_d", "msg_e", "msg_f"]
        result = layout(reopened, source, ids)
        assert result.observed_messages == len(ids)
        ordered = [reopened.message_slot(source, "ses_one", mid) for mid in ids]
        assert all(b - a == MESSAGE_SLOT_WIDTH for a, b in itertools.pairwise(ordered))
        assert ordered[2:4] == list(positions.values())
        with pytest.raises(OpenCodeIndexError):
            layout(reopened, source, ["msg_a", "msg_new", "msg_b"])

    asyncio.run(run())


def test_recent_suffix_never_renumbers_old_index_or_bypasses_capacity(tmp_path):
    async def run():
        _, _, source, index = await setup(tmp_path, limits=IndexLimits(max_messages=3))
        layout(index, source, ["msg_a", "msg_b"])
        scan = index.begin_layout(source, "ses_one")
        assert not index.reserve_recent(source, scan, ["msg_b", "msg_c", "msg_d"])
        assert index.reserve_recent(source, scan, ["msg_b", "msg_c"])
        assert index.message_slot(source, "ses_one", "msg_a") == 0
        assert index.message_slot(source, "ses_one", "msg_c") == 2 * MESSAGE_SLOT_WIDTH
        with pytest.raises(OpenCodeIndexError):
            layout(index, source, ["msg_extra", "msg_a", "msg_b", "msg_c"])

    asyncio.run(run())


def edit(index, statement, params=()):
    with closing(sqlite3.connect(index.path)) as conn, conn:
        conn.execute(statement, params)


def clean_error(error, reason="storage"):
    assert isinstance(error, OpenCodeIndexError)
    assert error.reason == reason
    assert error.__context__ is None
    assert error.__cause__ is None
    assert "synthetic-secret" not in str(error)


def test_construction_does_not_create_storage(tmp_path):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        writes = kv.writes
        path = tmp_path / "not-created.sqlite"
        index = TimelineIndex(kv, identity, path)
        assert not path.exists() and kv.writes == writes
        with pytest.raises(OpenCodeIndexError):
            index.reserve_revision(source)

    asyncio.run(run())


def test_real_kv_restart_slots_and_revision(tmp_path):
    async def run():
        kv = JsonKeyValueStore(tmp_path / "kv.json")
        _, identity, source, index = await setup(tmp_path, kv=kv)
        result = layout(index, source, ["msg_a", "msg_b"])
        assert result.observed_messages == 2 and result.revision == 1
        assert index.message_slot(source, "ses_one", "msg_a") == 0
        assert index.message_slot(source, "ses_one", "msg_b") == MESSAGE_SLOT_WIDTH
        assert index.reserve_revision(source) == 2
        reopened = TimelineIndex(kv, identity, index.path)
        reopened.initialize(source)
        assert reopened.reserve_revision(source) == 3
        assert reopened.message_slot(source, "ses_one", "msg_b") == MESSAGE_SLOT_WIDTH
        assert set(kv.get(INDEX_BINDING_KEY)) == {
            "version",
            "generation",
            "incarnation",
            "revisionFloor",
        }
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == 3
        raw = index.path.read_bytes()
        assert b"msg_a" not in raw and b"ses_one" not in raw

    asyncio.run(run())


def test_append_growth_and_omissions_never_reuse_slots(tmp_path):
    async def run():
        _, _, source, index = await setup(tmp_path)
        layout(index, source, ["msg_a", "msg_b", "msg_c"])
        layout(index, source, ["msg_a", "msg_c", "msg_d"])
        assert index.message_slot(source, "ses_one", "msg_b") == MESSAGE_SLOT_WIDTH
        assert index.message_slot(source, "ses_one", "msg_d") == 3 * MESSAGE_SLOT_WIDTH
        layout(index, source, [])
        layout(index, source, ["msg_e"])
        assert index.message_slot(source, "ses_one", "msg_e") == 4 * MESSAGE_SLOT_WIDTH
        layout(index, source, ["msg_b", "msg_d", "msg_e"])

    asyncio.run(run())


@pytest.mark.parametrize(
    "ids", [["msg_b", "msg_a"], ["msg_new", "msg_b"], ["msg_a", "msg_new", "msg_b"]]
)
def test_layout_reorder_or_middle_insert_rolls_back(tmp_path, ids):
    async def run():
        kv, _, source, index = await setup(tmp_path)
        layout(index, source, ["msg_a", "msg_b"])
        with pytest.raises(OpenCodeIndexError) as caught:
            layout(index, source, ids)
        clean_error(caught.value, "layout")
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == 1
        with pytest.raises(OpenCodeIndexError):
            index.message_slot(source, "ses_one", "msg_new")
        assert index.reserve_revision(source) == 2

    asyncio.run(run())


def test_pages_only_commit_after_complete_terminal(tmp_path):
    async def run():
        _, _, source, index = await setup(tmp_path)
        scan = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, scan, ["msg_a"])
        with pytest.raises(OpenCodeIndexError):
            index.message_slot(source, "ses_one", "msg_a")
        for complete in (False, None, 1, "true"):
            with pytest.raises(OpenCodeIndexError):
                index.finish_layout(source, scan, complete=complete)
        index.append_layout_page(source, scan, ["msg_b"])
        assert index.finish_layout(source, scan, complete=True).observed_messages == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "page",
    [
        ["msg_a", "msg_a"],
        ["msg_a"],
        ["msg_"],
        [None],
        [1],
        ["msg_\nsecret"],
        ["msg_\ud800"],
        ["msg_" + "a" * 513],
        ["bad"],
        ["msg_x"] * 101,
        "msg_x",
    ],
)
def test_invalid_page_and_cross_page_duplicate(tmp_path, page):
    async def run():
        _, _, source, index = await setup(tmp_path)
        scan = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, scan, ["msg_a"])
        with pytest.raises(OpenCodeIndexError) as caught:
            index.append_layout_page(source, scan, page)
        clean_error(caught.value, "layout")
        assert index.finish_layout(source, scan, complete=True).observed_messages == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "scan_kind", ["old", "none", "bad_token", "bad_session", "forged_null"]
)
def test_scan_tickets_cannot_be_reused_or_forged(tmp_path, scan_kind):
    async def run():
        _, _, source, index = await setup(tmp_path)
        old = index.begin_layout(source, "ses_one")
        current = index.begin_layout(source, "ses_two")
        scan = {
            "old": old,
            "none": None,
            "bad_token": replace(current, token=1),
            "bad_session": replace(current, session_id=1),
            "forged_null": LayoutScan(source.generation, None, None),
        }[scan_kind]
        if scan_kind == "forged_null":
            index.finish_layout(source, current, complete=True)
        with pytest.raises(OpenCodeIndexError) as caught:
            index.append_layout_page(source, scan, ["msg_a"])
        clean_error(caught.value, "layout")
        with pytest.raises(OpenCodeIndexError):
            index.finish_layout(source, scan, complete=True)

    asyncio.run(run())


def test_session_scope_and_scan_replacement(tmp_path):
    async def run():
        _, _, source, index = await setup(tmp_path)
        layout(index, source, ["msg_a", "msg_b"])
        layout(index, source, ["msg_b"], native="ses_two")
        assert index.message_slot(source, "ses_two", "msg_b") == 0
        scan = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, scan, ["msg_discarded"])
        layout(index, source, ["msg_c"])
        assert index.message_slot(source, "ses_one", "msg_c") == 2 * MESSAGE_SLOT_WIDTH
        with pytest.raises(OpenCodeIndexError):
            index.message_slot(source, "ses_one", "msg_discarded")

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "db_missing",
        "binding_missing",
        "binding_null",
        "incarnation",
        "floor_rollback",
        "bad_db",
        "empty_db",
        "kv_get_error",
    ],
)
def test_half_storage_or_corruption_fences_without_reset(tmp_path, kind):
    async def run():
        kv = (
            JsonKeyValueStore(tmp_path / "kv.json")
            if kind == "binding_null"
            else MemoryKV()
        )
        _, identity, source, index = await setup(tmp_path, kv=kv)
        layout(index, source, ["msg_a"])
        if kind == "db_missing":
            index.path.unlink()  # Only this test's exact temporary sidecar.
        elif kind == "binding_missing":
            del kv.values[INDEX_BINDING_KEY]
        elif kind == "binding_null":
            doc = kv.read_document()
            doc["values"][INDEX_BINDING_KEY] = None
            kv.write_document(doc)
        elif kind == "incarnation":
            kv.values[INDEX_BINDING_KEY]["incarnation"] = str(uuid.uuid4())
        elif kind == "floor_rollback":
            kv.values[INDEX_BINDING_KEY]["revisionFloor"] = 100
        elif kind == "bad_db":
            edit(index, "DROP TABLE staging")
        elif kind == "empty_db":
            for table in module._SCHEMA:
                edit(index, f"DROP TABLE {table}")
        else:
            kv.get_error = True
        before = index.path.read_bytes() if index.path.exists() else None
        reopened = TimelineIndex(kv, identity, index.path)
        with pytest.raises(OpenCodeIndexError) as caught:
            reopened.initialize(source)
        clean_error(caught.value)
        assert (index.path.read_bytes() if index.path.exists() else None) == before
        with pytest.raises(SourceIdentityError):
            identity.assert_current(source)

    asyncio.run(run())


@pytest.mark.parametrize(
    "statement,params",
    [
        ("UPDATE messages SET native=?", ("not-a-hash",)),
        ("UPDATE messages SET slot=-1", ()),
        ("UPDATE messages SET slot=?", (MAX_ORDER_SEQ,)),
        ("UPDATE messages SET session=?", ("opencode-" + "0" * 64,)),
        ("UPDATE sessions SET id=NULL", ()),
        ("UPDATE header SET scan=1,scan_session='bad'", ()),
        ("UPDATE header SET version=999", ()),
        ("INSERT INTO staging VALUES(0,?)", (hashlib.sha256(b"x").hexdigest(),)),
        ("ALTER TABLE staging ADD COLUMN extra TEXT", ()),
        ("CREATE TABLE unexpected(x)", ()),
        ("CREATE TABLE sqlitex(x)", ()),
    ],
)
def test_logical_schema_and_row_corruption_rejected(tmp_path, statement, params):
    async def run():
        kv, identity, source, index = await setup(tmp_path)
        layout(index, source, ["msg_a"])
        edit(index, statement, params)
        with pytest.raises(OpenCodeIndexError) as caught:
            TimelineIndex(kv, identity, index.path).initialize(source)
        clean_error(caught.value)

    asyncio.run(run())


def test_stage_position_gap_is_corruption(tmp_path):
    async def run():
        kv, identity, source, index = await setup(tmp_path)
        scan = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, scan, ["msg_a"])
        edit(index, "UPDATE staging SET position=9")
        with pytest.raises(OpenCodeIndexError):
            TimelineIndex(kv, identity, index.path).initialize(source)

    asyncio.run(run())


@pytest.mark.parametrize("point", ["reserve", "finish"])
def test_db_commit_kv_failure_recovers_only_forward(tmp_path, point):
    async def run():
        kv, identity, source, index = await setup(tmp_path)
        scan = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, scan, ["msg_a"])
        original = copy.deepcopy(kv.values[INDEX_BINDING_KEY])
        kv.set_error = True
        with pytest.raises(OpenCodeIndexError) as caught:
            index.reserve_revision(
                source
            ) if point == "reserve" else index.finish_layout(
                source, scan, complete=True
            )
        clean_error(caught.value)
        assert kv.values[INDEX_BINDING_KEY] == original
        kv.set_error = False
        # Recalibrate the same persisted source without any remote service.
        source2 = await identity.calibrate(TARGET, never_fetch)
        reopened = TimelineIndex(kv, identity, index.path)
        reopened.initialize(source2)
        assert kv.values[INDEX_BINDING_KEY]["revisionFloor"] == 1
        assert reopened.reserve_revision(source2) == 2
        if point == "finish":
            assert reopened.message_slot(source2, "ses_one", "msg_a") == 0

    asyncio.run(run())


def test_source_change_requires_explicit_rotation(tmp_path):
    async def run():
        kv, identity, source, index = await setup(tmp_path)
        layout(index, source, ["msg_a", "msg_b"])
        old_binding = copy.deepcopy(kv.values[INDEX_BINDING_KEY])
        target = SourceTarget(
            "new-source", ("new", 3, "http://127.0.0.1:43212", "2.2.5")
        )
        request = await challenge(identity, target)

        async def never(_):
            raise AssertionError("no native probe")

        fresh = await identity.calibrate(
            target, never, decision="new", confirmation=request.challenge_token
        )
        for action in (
            lambda: index.reserve_revision(fresh),
            lambda: index.begin_layout(fresh, "ses_one"),
        ):
            with pytest.raises(OpenCodeIndexError):
                action()
        assert kv.values[INDEX_BINDING_KEY] == old_binding
        index.initialize(fresh)
        assert kv.values[INDEX_BINDING_KEY]["incarnation"] != old_binding["incarnation"]
        assert kv.values[INDEX_BINDING_KEY]["generation"] == fresh.generation
        with pytest.raises(OpenCodeIndexError):
            index.message_slot(fresh, "ses_one", "msg_a")
        assert layout(index, fresh, ["msg_b"]).revision == 1
        assert index.message_slot(fresh, "ses_one", "msg_b") == 0
        with pytest.raises(SourceIdentityError):
            index.reserve_revision(source)

    asyncio.run(run())


def test_capacity_keeps_existing_mappings_and_revisions_usable(tmp_path):
    async def run():
        limits = IndexLimits(max_sessions=1, max_messages=2, max_staged=2)
        _, _, source, index = await setup(tmp_path, limits=limits)
        layout(index, source, ["msg_a", "msg_b"])
        for native in ("ses_one", "ses_two"):
            with pytest.raises(OpenCodeIndexError) as caught:
                layout(index, source, ["msg_c"], native=native)
            clean_error(caught.value, "capacity")
        assert layout(index, source, ["msg_a", "msg_b"]).revision == 2
        assert index.message_slot(source, "ses_one", "msg_b") == MESSAGE_SLOT_WIDTH
        assert index.reserve_revision(source) == 3
        scan = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, scan, ["msg_a", "msg_b"])
        with pytest.raises(OpenCodeIndexError) as caught:
            index.append_layout_page(source, scan, ["msg_c"])
        clean_error(caught.value, "capacity")
        assert index.finish_layout(source, scan, complete=True).observed_messages == 2

    asyncio.run(run())


def test_order_and_revision_integer_ceilings(tmp_path):
    async def run():
        _, _, source, index = await setup(tmp_path)
        layout(index, source, ["msg_a"])
        final_slot = (MAX_ORDER_SEQ + 1) // MESSAGE_SLOT_WIDTH - 1
        edit(index, "UPDATE messages SET slot=?", (final_slot,))
        assert (
            index.message_slot(source, "ses_one", "msg_a")
            == final_slot * MESSAGE_SLOT_WIDTH
        )
        with pytest.raises(OpenCodeIndexError) as caught:
            layout(index, source, ["msg_a", "msg_b"])
        clean_error(caught.value, "capacity")
        edit(index, "UPDATE header SET revision=?", (MAX_SAFE_INTEGER,))
        with pytest.raises(OpenCodeIndexError) as caught:
            index.reserve_revision(source)
        clean_error(caught.value, "capacity")

    asyncio.run(run())


@pytest.mark.parametrize(
    "code,reason",
    [
        (sqlite3.SQLITE_BUSY, "busy"),
        (sqlite3.SQLITE_LOCKED, "busy"),
        (sqlite3.SQLITE_FULL, "capacity"),
        (sqlite3.SQLITE_IOERR, "storage"),
    ],
)
def test_sqlite_failure_rollback_and_sanitization(tmp_path, monkeypatch, code, reason):
    async def run():
        _, identity, source, index = await setup(tmp_path)
        original = index._next_revision

        def fail(conn, head):
            original(conn, head)
            error = sqlite3.OperationalError("synthetic-secret path credential")
            error.sqlite_errorcode = code
            raise error

        monkeypatch.setattr(index, "_next_revision", fail)
        with pytest.raises(OpenCodeIndexError) as caught:
            index.reserve_revision(source)
        clean_error(caught.value, reason)
        monkeypatch.setattr(index, "_next_revision", original)
        if reason != "storage":
            assert index.reserve_revision(source) == 1
        else:
            with pytest.raises(SourceIdentityError):
                identity.assert_current(source)

    asyncio.run(run())


def test_real_sqlite_busy_is_bounded_and_retryable(tmp_path):
    async def run():
        _, _, source, index = await setup(tmp_path)
        with closing(sqlite3.connect(index.path)) as held:
            held.execute("BEGIN IMMEDIATE")
            with pytest.raises(OpenCodeIndexError) as caught:
                index.reserve_revision(source)
            clean_error(caught.value, "busy")
            held.rollback()
        assert index.reserve_revision(source) == 1

    asyncio.run(run())


def test_running_owned_null_is_not_overwritten(tmp_path):
    async def run():
        kv = JsonKeyValueStore(tmp_path / "kv.json")
        _, _, source, index = await setup(tmp_path, kv=kv)
        document = kv.read_document()
        document["values"][INDEX_BINDING_KEY] = None
        kv.write_document(document)
        before = kv.path.read_bytes()
        with pytest.raises(OpenCodeIndexError) as caught:
            index.reserve_revision(source)
        clean_error(caught.value)
        assert kv.path.read_bytes() == before

    asyncio.run(run())


@pytest.mark.parametrize("point", ["create", "schema", "binding"])
def test_bootstrap_failure_never_recreates_half_index(tmp_path, monkeypatch, point):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        index = TimelineIndex(kv, identity, tmp_path / "bootstrap.sqlite")
        with monkeypatch.context() as patch:
            if point == "create":

                def fail(*_args, **_kwargs):
                    raise OSError("synthetic-secret file path")

                patch.setattr(module.os, "open", fail)
            elif point == "schema":
                patch.setitem(module._SCHEMA, "staging", "INVALID synthetic-secret SQL")
            else:
                kv.set_error = True
            with pytest.raises(OpenCodeIndexError) as caught:
                index.initialize(source)
            clean_error(caught.value)
        assert INDEX_BINDING_KEY not in kv.values
        if point != "create":
            assert index.path.exists()
            before = index.path.read_bytes()
            kv.set_error = False
            source2 = await identity.calibrate(TARGET, never_fetch)
            with pytest.raises(OpenCodeIndexError):
                TimelineIndex(kv, identity, index.path).initialize(source2)
            assert index.path.read_bytes() == before

    asyncio.run(run())


def test_rotation_kv_failure_does_not_rebind_or_reset_again(tmp_path):
    async def run():
        kv, identity, source, index = await setup(tmp_path)
        layout(index, source, ["msg_a"])
        target = SourceTarget(
            "rotation-source", ("new", 5, "http://127.0.0.1:43212", "2.2.5")
        )
        request = await challenge(identity, target)
        fresh = await identity.calibrate(
            target, never_fetch, decision="new", confirmation=request.challenge_token
        )
        old = copy.deepcopy(kv.values[INDEX_BINDING_KEY])
        kv.set_error = True
        with pytest.raises(OpenCodeIndexError) as caught:
            index.initialize(fresh)
        clean_error(caught.value)
        assert kv.values[INDEX_BINDING_KEY] == old
        before = index.path.read_bytes()
        kv.set_error = False
        recalibrated = await identity.calibrate(target, never_fetch)
        with pytest.raises(OpenCodeIndexError):
            TimelineIndex(kv, identity, index.path).initialize(recalibrated)
        assert index.path.read_bytes() == before

    asyncio.run(run())


def test_kv_changed_between_db_commit_and_floor_is_not_replaced(tmp_path, monkeypatch):
    async def run():
        kv = JsonKeyValueStore(tmp_path / "kv.json")
        _, _, source, index = await setup(tmp_path, kv=kv)
        original = index._floor

        def change(source, revision):
            document = kv.read_document()
            document["values"][INDEX_BINDING_KEY] = None
            kv.write_document(document)
            original(source, revision)

        monkeypatch.setattr(index, "_floor", change)
        with pytest.raises(OpenCodeIndexError) as caught:
            index.reserve_revision(source)
        clean_error(caught.value)
        assert kv.read_document()["values"][INDEX_BINDING_KEY] is None

    asyncio.run(run())


def test_real_sqlite_full_preserves_prior_slots_and_revision(tmp_path):
    async def run():
        _, _, source, index = await setup(
            tmp_path, limits=IndexLimits(max_main_bytes=131072)
        )
        layout(index, source, ["msg_kept"])
        scan = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, scan, ["msg_kept"])
        capacity = False
        for page in range(100):
            try:
                index.append_layout_page(
                    source, scan, [f"msg_{page}_{n}" for n in range(100)]
                )
            except OpenCodeIndexError as error:
                clean_error(error, "capacity")
                capacity = True
                break
        assert capacity
        assert index.path.stat().st_size <= 131072
        assert index.message_slot(source, "ses_one", "msg_kept") == 0
        assert index.reserve_revision(source) == 2

    asyncio.run(run())


def test_multiple_pages_are_streamed_and_restart_replaces_abandoned_scan(tmp_path):
    async def run():
        kv, identity, source, index = await setup(tmp_path)
        ids = [f"msg_{n}" for n in range(201)]
        assert layout(index, source, ids).observed_messages == 201
        for n in (0, 99, 100, 200):
            assert (
                index.message_slot(source, "ses_one", ids[n]) == n * MESSAGE_SLOT_WIDTH
            )
        abandoned = index.begin_layout(source, "ses_one")
        index.append_layout_page(source, abandoned, ["msg_ghost"])
        reopened = TimelineIndex(kv, identity, index.path)
        reopened.initialize(source)
        layout(reopened, source, ids + ["msg_new"])
        with pytest.raises(OpenCodeIndexError):
            reopened.finish_layout(source, abandoned, complete=True)
        with pytest.raises(OpenCodeIndexError):
            reopened.message_slot(source, "ses_one", "msg_ghost")
        assert (
            reopened.message_slot(source, "ses_one", "msg_new")
            == 201 * MESSAGE_SLOT_WIDTH
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_sessions": 0},
        {"max_sessions": True},
        {"max_messages": 100001},
        {"max_staged": 100001},
        {"max_main_bytes": 4096},
        {"max_main_bytes": 32769},
    ],
)
def test_limits_are_strict(kwargs):
    with pytest.raises(ValueError):
        IndexLimits(**kwargs)
