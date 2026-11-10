from __future__ import annotations

import asyncio
import copy
import hashlib
import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError, replace

import pytest
from test_opencode_identity import TARGET, MemoryKV, admitted, challenge, never_fetch
from test_opencode_timeline_index import clean_error, edit, layout
from test_opencode_timeline_index import setup as index_setup
from test_opencode_timeline_parts import saved as saved_parts
from test_opencode_timeline_receipts import saved as saved_receipts
from test_opencode_timeline_receipts import setup as receipt_setup

from connector.runtimes.opencode.identity import SourceIdentityError, SourceTarget
from connector.runtimes.opencode.timeline_index import (
    INDEX_BINDING_KEY,
    MESSAGE_SLOT_WIDTH,
    IndexLimits,
    OpenCodeIndexError,
    TimelineIndex,
)


def digest(native):
    return hashlib.sha256(native.encode()).hexdigest()


def rows(index, table):
    with closing(sqlite3.connect(index.path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]


def page(index, source, commit, **kwargs):
    return index.missing_message_page(source, "ses_one", commit, **kwargs)


def test_presence_missing_reappearance_stable_slots_without_native_ids(tmp_path):
    async def run():
        kv, _, source, index = await index_setup(tmp_path)
        original = layout(index, source, ["msg_PRIVATE_A", "msg_PRIVATE_B"])
        assert page(index, source, original).items == ()
        missing = layout(index, source, ["msg_PRIVATE_B"])
        value = page(index, source, missing)
        assert len(value.items) == 1 and value.next_cursor is None
        assert value.items[0].native_hash == digest("msg_PRIVATE_A")
        assert value.items[0].first_order_seq == 0
        assert missing.generation == source.generation
        assert missing.incarnation == kv.get(INDEX_BINDING_KEY)["incarnation"]
        assert (
            index.message_slot(source, "ses_one", "msg_PRIVATE_B") == MESSAGE_SLOT_WIDTH
        )
        returned = layout(
            index, source, ["msg_PRIVATE_A", "msg_PRIVATE_B", "msg_PRIVATE_C"]
        )
        assert page(index, source, returned).items == ()
        assert (
            index.message_slot(source, "ses_one", "msg_PRIVATE_C")
            == 2 * MESSAGE_SLOT_WIDTH
        )
        serialized = (
            repr(rows(index, "presence")) + repr(rows(index, "layouts")) + repr(value)
        )
        assert "PRIVATE" not in serialized
        with pytest.raises(FrozenInstanceError):
            value.items = ()
        with pytest.raises(FrozenInstanceError):
            value.items[0].first_order_seq = 5
        with pytest.raises(OpenCodeIndexError):
            page(index, source, original)

    asyncio.run(run())


def test_keyset_pages_cover_hashes_once_with_bounded_return_size(tmp_path):
    async def run():
        _, _, source, index = await index_setup(tmp_path)
        ids = [f"msg_{i}" for i in range(1005)]
        layout(index, source, ids)
        commit = layout(index, source, [])
        first = page(index, source, commit)
        assert (
            len(first.items) == 1000
            and first.next_cursor == first.items[-1].native_hash
        )
        last = page(index, source, commit, after=first.next_cursor)
        assert len(last.items) == 5 and last.next_cursor is None
        combined = [*first.items, *last.items]
        assert [i.native_hash for i in combined] == sorted(map(digest, ids))
        slots = {digest(native): i * MESSAGE_SLOT_WIDTH for i, native in enumerate(ids)}
        assert all(i.first_order_seq == slots[i.native_hash] for i in combined)
        assert page(index, source, commit, after=last.items[-1].native_hash).items == ()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "copy",
        "new_scan",
        "failed_scan",
        "initialize",
        "new_index",
        "other_session",
        "none",
    ],
)
def test_only_current_original_instance_capability_authorizes_page(tmp_path, kind):
    async def run():
        kv, identity, source, index = await index_setup(tmp_path)
        layout(index, source, ["msg_a"])
        commit = layout(index, source, [])
        if kind == "copy":
            commit = replace(commit)
        elif kind in {"new_scan", "failed_scan"}:
            scan = index.begin_layout(source, "ses_one")
            assert rows(index, "layouts") == [] and rows(index, "presence") == []
            if kind == "failed_scan":
                with pytest.raises(OpenCodeIndexError):
                    index.append_layout_page(source, scan, ["msg_a", "msg_a"])
        elif kind == "initialize":
            index.initialize(source)
        elif kind == "new_index":
            index = TimelineIndex(kv, identity, index.path)
            index.initialize(source)
        elif kind == "other_session":
            commit = layout(index, source, [], native="ses_other")
        else:
            commit = None
        with pytest.raises(OpenCodeIndexError) as caught:
            page(index, source, commit)
        clean_error(caught.value, "layout")

    asyncio.run(run())


def test_other_session_scan_and_unrelated_revisions_do_not_revoke_capability(tmp_path):
    async def run():
        _, _, source, index = await index_setup(tmp_path)
        layout(index, source, ["msg_a"])
        commit = layout(index, source, [])
        layout(index, source, ["msg_b"], native="ses_other")
        index.reserve_revision(source)
        index.begin_layout(source, "ses_third")
        assert page(index, source, commit).items[0].native_hash == digest("msg_a")
        assert len(index._layouts) == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 1001},
        {"limit": True},
        {"after": []},
        {"after": "bad"},
        {"after": "0" * 64},
    ],
)
def test_invalid_limits_or_cursor_are_not_silent_empty_pages(tmp_path, kwargs):
    async def run():
        _, _, source, index = await index_setup(tmp_path)
        commit = layout(index, source, [])
        with pytest.raises(OpenCodeIndexError) as caught:
            page(index, source, commit, **kwargs)
        clean_error(caught.value, "layout")

    asyncio.run(run())


def test_present_hash_cannot_be_used_as_absent_cursor(tmp_path):
    async def run():
        _, _, source, index = await index_setup(tmp_path)
        layout(index, source, ["msg_a", "msg_b"])
        commit = layout(index, source, ["msg_a"])
        with pytest.raises(OpenCodeIndexError) as caught:
            page(index, source, commit, after=digest("msg_a"))
        clean_error(caught.value, "layout")

    asyncio.run(run())


def test_empty_sessions_count_towards_capacity_and_registry_is_bounded(tmp_path):
    async def run():
        _, _, source, index = await index_setup(
            tmp_path, limits=IndexLimits(max_sessions=2)
        )
        first = layout(index, source, [])
        second = layout(index, source, [], native="ses_second")
        with pytest.raises(OpenCodeIndexError) as caught:
            layout(index, source, [], native="ses_third")
        clean_error(caught.value, "capacity")
        assert (
            len(rows(index, "sessions"))
            == len(rows(index, "layouts"))
            == len(index._layouts)
            == 2
        )
        assert rows(index, "presence") == []
        assert page(index, source, first).items == ()
        assert index.missing_message_page(source, "ses_second", second).items == ()

    asyncio.run(run())


def test_small_bootstrap_budget_preserves_partial_file_and_grants_no_evidence(tmp_path):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        index = TimelineIndex(
            kv,
            identity,
            tmp_path / "small.sqlite",
            limits=IndexLimits(max_main_bytes=65536),
        )
        with pytest.raises(OpenCodeIndexError) as caught:
            index.initialize(source)
        clean_error(caught.value)
        assert index.path.exists() and index.path.stat().st_size <= 65536
        assert index._layouts == {} and kv.get(INDEX_BINDING_KEY) is None
        preserved = index.path.read_bytes()
        source = await identity.calibrate(TARGET, never_fetch)
        with pytest.raises(OpenCodeIndexError) as caught:
            TimelineIndex(kv, identity, index.path).initialize(source)
        clean_error(caught.value)
        assert index.path.read_bytes() == preserved

    asyncio.run(run())


def legacy(index, version):
    with closing(sqlite3.connect(index.path)) as conn, conn:
        conn.execute("DROP TABLE presence")
        conn.execute("DROP TABLE layouts")
        if version < 3:
            conn.execute("DROP TABLE receipts")
        if version < 2:
            conn.execute("DROP TABLE parts")
        conn.execute("UPDATE header SET version=?", (version,))
        conn.execute(f"PRAGMA user_version={version}")


@pytest.mark.parametrize("version", [1, 2, 3])
def test_migration_preserves_old_facts_but_grants_no_missing_authority(
    tmp_path, version
):
    async def run():
        kv, index, _, args, _, _ = await receipt_setup(tmp_path)
        source = args["source"]
        prior_parts, prior_receipts = saved_parts(index), saved_receipts(index)
        binding = kv.get(INDEX_BINDING_KEY)
        legacy(index, version)
        fresh = TimelineIndex(kv, args["identity"], index.path)
        fresh.initialize(source)
        assert kv.get(INDEX_BINDING_KEY) == binding
        assert rows(fresh, "layouts") == rows(fresh, "presence") == []
        assert saved_parts(fresh) == (prior_parts if version >= 2 else [])
        assert saved_receipts(fresh) == (prior_receipts if version >= 3 else [])
        assert fresh.message_slot(source, "ses_one", "msg_two") == MESSAGE_SLOT_WIDTH
        assert fresh._layouts == {}
        complete = layout(fresh, source, ["msg_two"])
        assert page(fresh, source, complete).items[0].native_hash == digest("msg_one")
        assert complete.revision > binding["revisionFloor"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "point",
    [
        "CREATE TABLE layouts",
        "CREATE TABLE presence",
        "UPDATE header SET version=4",
        "PRAGMA user_version=4",
        "commit",
    ],
)
def test_v3_migration_fault_rolls_back_without_new_evidence(
    tmp_path, monkeypatch, point
):
    async def run():
        kv, identity, source, index = await index_setup(tmp_path)
        layout(index, source, ["msg_a"])
        binding = kv.get(INDEX_BINDING_KEY)
        legacy(index, 3)
        original = index._connect
        hit = False

        class Fault:
            def __init__(self):
                self.conn = original()

            def execute(self, statement, *params):
                nonlocal hit
                result = self.conn.execute(statement, *params)
                if statement.startswith(point):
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
            index.initialize(source)
        clean_error(caught.value)
        assert hit and kv.get(INDEX_BINDING_KEY) == binding
        with closing(sqlite3.connect(index.path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
            assert conn.execute("SELECT version FROM header").fetchone()[0] == 3
            assert not conn.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('layouts','presence')"
            ).fetchall()
        monkeypatch.setattr(index, "_connect", original)
        source = await identity.calibrate(TARGET, never_fetch)
        fresh = TimelineIndex(kv, identity, index.path)
        fresh.initialize(source)
        assert rows(fresh, "presence") == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE layouts SET observed=0",
        "UPDATE layouts SET observed=1.5",
        "UPDATE layouts SET revision=0",
        "UPDATE layouts SET revision=9999",
        "UPDATE presence SET present=2",
        "UPDATE presence SET present=NULL",
        "UPDATE presence SET layout_revision=0",
        "UPDATE presence SET layout_revision=NULL",
        "DELETE FROM presence",
        "UPDATE presence SET native='foreign'",
    ],
)
@pytest.mark.parametrize("boundary", ["page", "initialize"])
def test_corrupt_presence_or_counts_fail_closed(tmp_path, statement, boundary):
    async def run():
        kv, identity, source, index = await index_setup(tmp_path)
        commit = layout(index, source, ["msg_a"])
        edit(index, statement)
        with pytest.raises(OpenCodeIndexError) as caught:
            if boundary == "page":
                page(index, source, commit)
            else:
                TimelineIndex(kv, identity, index.path).initialize(source)
        clean_error(caught.value)

    asyncio.run(run())


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO presence VALUES(NULL,NULL,NULL,NULL)",
        "INSERT INTO presence SELECT NULL,native,layout_revision,present FROM presence",
        "INSERT INTO presence SELECT session,NULL,layout_revision,present FROM presence",
    ],
)
def test_nullable_foreign_keys_cannot_hide_uncovered_presence(tmp_path, statement):
    async def run():
        kv, identity, source, index = await index_setup(tmp_path)
        layout(index, source, ["msg_a"])
        edit(index, statement)
        with closing(sqlite3.connect(index.path)) as conn:
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(OpenCodeIndexError) as caught:
            TimelineIndex(kv, identity, index.path).initialize(source)
        clean_error(caught.value)

    asyncio.run(run())


def test_finish_kv_failure_never_grants_capability_and_restart_requires_rescan(
    tmp_path,
):
    async def run():
        kv, identity, source, index = await index_setup(tmp_path)
        layout(index, source, ["msg_a"])
        scan = index.begin_layout(source, "ses_one")
        kv.set_error = True
        with pytest.raises(OpenCodeIndexError):
            index.finish_layout(source, scan, complete=True)
        assert index._layouts == {}
        kv.set_error = False
        source = await identity.calibrate(TARGET, never_fetch)
        fresh = TimelineIndex(kv, identity, index.path)
        fresh.initialize(source)
        assert len(rows(fresh, "presence")) == 1 and fresh._layouts == {}
        complete = layout(fresh, source, [])
        assert len(page(fresh, source, complete).items) == 1

    asyncio.run(run())


def test_source_rotation_clears_only_owned_new_tables_and_old_capabilities(tmp_path):
    async def run():
        kv, identity, source, index = await index_setup(tmp_path)
        commit = layout(index, source, ["msg_a"])
        target = SourceTarget(
            TARGET.logical_source,
            ("new-startup", 124, TARGET.connection_generation[2], "2.2.5"),
        )
        request = await challenge(identity, target)
        fresh_source = await identity.calibrate(
            target, never_fetch, decision="new", confirmation=request.challenge_token
        )
        with pytest.raises(SourceIdentityError):
            page(index, source, commit)
        unrelated = copy.deepcopy(kv.values["unrelated"])
        index.initialize(fresh_source)
        assert index._layouts == {} and kv.values["unrelated"] == unrelated
        assert (
            rows(index, "layouts")
            == rows(index, "presence")
            == rows(index, "messages")
            == []
        )
        with pytest.raises(OpenCodeIndexError):
            page(index, fresh_source, commit)
        empty = layout(index, fresh_source, [])
        assert empty.revision == 1 and page(index, fresh_source, empty).items == ()

    asyncio.run(run())
