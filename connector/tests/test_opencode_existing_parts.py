"""Existing-only is a local transaction constraint, never live authority."""

from __future__ import annotations

import asyncio
import copy
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from test_opencode_identity import challenge, never_fetch
from test_opencode_timeline import tool
from test_opencode_timeline_index import edit, layout
from test_opencode_timeline_parts import prepare, projection, saved, setup
from test_opencode_timeline_receipts import response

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
from connector.runtimes.opencode.timeline_receipts import TimelineReceiptJournal
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY

PARTS = [
    {"type": "text", "text": "first"},
    tool(tool_id="tool_a"),
    {"type": "text", "text": "second"},
    {"type": "reasoning", "text": "thought"},
]


def existing(ledger, args, value, *, message="msg_one"):
    return ledger.prepare_existing_message(args["source"], "ses_one", message, value)


def snapshot(kv, index):
    with closing(sqlite3.connect(index.path)) as conn:
        tables = {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in (
                "header",
                "sessions",
                "messages",
                "staging",
                "parts",
                "receipts",
                "layouts",
                "presence",
            )
        }
    return tables, copy.deepcopy(kv.get(INDEX_BINDING_KEY)), kv.writes


def test_sparse_existing_updates_preserve_ids_slots_root_and_omitted_rows(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        first = prepare(ledger, args, value)
        before = saved(index)
        text = replace(
            value.items[3], content={"kind": "markdown", "text": "changed中文"}
        )
        sparse = replace(value, items=(value.items[0], text), complete=False)
        result = existing(ledger, args, sparse)
        assert result.representation_complete is False and result.tombstone_count == 0
        assert [item.id for item in result.items] == [
            first.items[0].id,
            first.items[3].id,
        ]
        assert [item.order_seq for item in result.items] == [0, 3]
        assert result.revision > first.revision
        assert result.items[0].content == first.items[0].content
        assert result.items[0].content[PROJECTION_CONTENT_KEY]["hidden"] is True
        assert result.items[1].content["text"] == "changed中文"
        after = saved(index)
        assert len(after) == len(before) == 5
        assert after[1:3] == before[1:3] and after[4] == before[4]
        assert after[0][4] == before[0][4]  # Root digest unchanged, revision advanced.
        assert after[3][4] != before[3][4]
        assert kv.get(INDEX_BINDING_KEY)["revisionFloor"] == result.revision

    asyncio.run(run())


def test_second_message_requires_real_nonzero_saved_slots(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS, message="msg_two")
        first = prepare(ledger, args, value, message="msg_two")
        partial = replace(value, complete=False)
        before = snapshot(kv, index)
        with pytest.raises(OpenCodeIndexError, match="layout"):
            existing(ledger, args, partial, message="msg_two")
        assert snapshot(kv, index) == before
        partial = replace(
            partial,
            items=tuple(
                replace(item, order_seq=MESSAGE_SLOT_WIDTH + item.order_seq)
                for item in partial.items
            ),
        )
        result = existing(ledger, args, partial, message="msg_two")
        assert [item.order_seq for item in result.items] == [
            i.order_seq for i in first.items
        ]
        assert result.tombstone_count == 0

    asyncio.run(run())


@pytest.mark.parametrize("root_kind", ["hidden", "error", "gap"])
def test_root_is_preserved_including_visible_error_and_partial_gap(tmp_path, root_kind):
    async def run():
        _, index, ledger, args = await setup(tmp_path)
        native = {
            "id": "msg_one",
            "type": "assistant",
            "time": {"created": 1},
            "content": copy.deepcopy(PARTS),
        }
        if root_kind == "error":
            native["error"] = {"type": "SyntheticError", "message": "private"}
        elif root_kind == "gap":
            native["content"].append({"type": "unsupported"})
        value = project_native_message(native, **args, first_order_seq=0, revision=1)
        first = prepare(ledger, args, value)
        result = existing(ledger, args, replace(value, complete=False))
        assert result.items[0].content == first.items[0].content
        assert result.items[0].type == first.items[0].type
        assert result.items[0].status == first.items[0].status
        assert result.items[0].content_hash == first.items[0].content_hash
        assert result.revision > first.revision
        assert "private" not in repr(result)
        assert result.tombstone_count == 0
        assert len(saved(index)) == 5

    asyncio.run(run())


@pytest.mark.parametrize(
    "mutation",
    [
        "root_text",
        "root_status",
        "hide_error",
        "root_role",
        "root_gap",
        "unknown_tail",
        "mixed_tail",
        "hidden_part",
        "incoming_hidden",
        "bad_slot",
        "bad_root_slot",
        "reorder",
        "duplicate",
        "missing_root",
        "wrong_message",
        "wrong_session",
        "wrong_runtime",
        "complete",
        "bool_complete",
    ],
)
def test_rejections_are_atomic_before_next_revision(tmp_path, monkeypatch, mutation):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        if mutation == "hide_error":
            # Persist a visible failure card, then attempt to replace with hidden root.
            error_root = replace(
                value.items[0],
                status="failed",
                content={
                    "kind": "error",
                    "text": "Preserved error",
                },
            )
            prepare(ledger, args, replace(value, items=(error_root, *value.items[1:])))
        else:
            prepare(ledger, args, value)
        partial = replace(value, complete=False)
        if mutation == "root_text":
            partial = replace(
                partial,
                items=(
                    replace(
                        value.items[0],
                        status="failed",
                        content={"kind": "error", "text": "changed"},
                    ),
                    *value.items[1:],
                ),
            )
        elif mutation == "root_status":
            partial = replace(
                partial,
                items=(replace(value.items[0], status="done"), *value.items[1:]),
            )
        elif mutation == "root_role":
            partial = replace(
                partial, items=(replace(value.items[0], role="user"), *value.items[1:])
            )
        elif mutation == "root_gap":
            root = replace(
                value.items[0],
                status="done",
                content={"kind": "notice", "text": "gap"},
                metadata={
                    **value.items[0].metadata,
                    "projectionPartial": True,
                    "projectionGap": "unsupported_part_type",
                },
            )
            partial = replace(partial, items=(root, *value.items[1:]))
        elif mutation in ("unknown_tail", "mixed_tail"):
            new_value = projection(args, PARTS + [{"type": "text", "text": "new"}])
            partial = replace(new_value, complete=False)
            if mutation == "mixed_tail":
                updated = replace(
                    partial.items[1], content={"kind": "markdown", "text": "changed"}
                )
                partial = replace(
                    partial, items=(partial.items[0], updated, *partial.items[2:])
                )
        elif mutation == "hidden_part":
            # Hide tool_a through an ordinary complete native history projection.
            prepare(
                ledger,
                args,
                projection(args, [p for p in PARTS if p["type"] != "tool"]),
            )
        elif mutation == "incoming_hidden":
            partial = replace(
                partial,
                items=(
                    value.items[0],
                    replace(value.items[1], status="hidden"),
                    *value.items[2:],
                ),
            )
        elif mutation == "bad_slot":
            partial = replace(
                partial,
                items=(
                    value.items[0],
                    replace(value.items[1], order_seq=99),
                    *value.items[2:],
                ),
            )
        elif mutation == "bad_root_slot":
            partial = replace(
                partial, items=(replace(value.items[0], order_seq=99), *value.items[1:])
            )
        elif mutation == "reorder":
            partial = replace(
                partial,
                items=(value.items[0], value.items[3], value.items[2], value.items[1]),
            )
        elif mutation == "duplicate":
            partial = replace(partial, items=(*partial.items, partial.items[1]))
        elif mutation == "missing_root":
            partial = replace(partial, items=partial.items[1:])
        elif mutation == "wrong_message":
            partial = replace(
                projection(args, PARTS, message="msg_two"), complete=False
            )
        elif mutation == "wrong_session":
            partial = replace(
                partial,
                items=tuple(
                    replace(item, session_id="foreign") for item in value.items
                ),
            )
        elif mutation == "wrong_runtime":
            partial = replace(
                partial,
                items=tuple(
                    replace(item, source={**item.source, "runtimeId": "foreign"})
                    for item in value.items
                ),
            )
        elif mutation == "complete":
            partial = value
        elif mutation == "bool_complete":
            partial = replace(partial, complete=0)
        before = snapshot(kv, index)
        calls = []
        original = index._next_revision

        def next_revision(*values):
            calls.append(True)
            return original(*values)

        monkeypatch.setattr(index, "_next_revision", next_revision)
        with pytest.raises((OpenCodeProtocolError, OpenCodeIndexError)):
            existing(ledger, args, partial)
        assert calls == []
        assert snapshot(kv, index) == before
        args["identity"].assert_current(args["source"])

    asyncio.run(run())


@pytest.mark.parametrize("seed", ["none", "empty", "root_only"])
def test_unknown_messages_or_unseeded_parts_cannot_create_slots(tmp_path, seed):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        message = "msg_missing" if seed == "none" else "msg_one"
        if seed == "root_only":
            prepare(ledger, args, projection(args))
        partial = replace(projection(args, PARTS, message=message), complete=False)
        before = snapshot(kv, index)
        with pytest.raises(OpenCodeIndexError, match="layout"):
            existing(ledger, args, partial, message=message)
        assert snapshot(kv, index) == before

    asyncio.run(run())


def test_sparse_projection_can_skip_hidden_omissions_but_never_revive_them(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        original = projection(args, PARTS)
        prepare(ledger, args, original)
        prepare(
            ledger, args, projection(args, [p for p in PARTS if p["type"] != "tool"])
        )
        hidden = saved(index)[2]
        assert hidden[-1] == 1
        sparse = replace(
            original, items=(original.items[0], original.items[3]), complete=False
        )
        result = existing(ledger, args, sparse)
        assert result.tombstone_count == 0 and saved(index)[2] == hidden
        before = snapshot(kv, index)
        with pytest.raises(OpenCodeIndexError):
            existing(ledger, args, replace(original, complete=False))
        assert snapshot(kv, index) == before
        # Original full path retains its distinct native-history authority.
        assert prepare(ledger, args, original).tombstone_count == 0
        assert saved(index)[2][-1] == 0

    asyncio.run(run())


def test_max_parts_capacity_and_reopen_allow_existing_only_updates(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path, limits=IndexLimits(max_parts=5))
        original = projection(args, PARTS)
        prepare(ledger, args, original)
        restarted = TimelineIndex(
            kv, args["identity"], index.path, limits=IndexLimits(max_parts=5)
        )
        restarted.initialize(args["source"])
        ledger = PartLedger(restarted, runtime_id=args["runtime_id"])
        result = existing(ledger, args, replace(original, complete=False))
        assert len(result.items) == len(saved(index)) == 5
        assert result.tombstone_count == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    "operation", ["append", "remove", "resurrect", "normalize_order"]
)
def test_full_prepare_compatibility_is_not_narrowed_by_existing_only(
    tmp_path, operation
):
    async def run():
        _, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        prepare(ledger, args, value)
        if operation == "append":
            value = projection(args, PARTS + [tool(tool_id="tool_b")])
            result = prepare(ledger, args, value)
            assert len(result.items) == 6
        elif operation == "remove":
            result = prepare(ledger, args, projection(args))
            assert result.tombstone_count == 4
        elif operation == "resurrect":
            prepare(ledger, args, projection(args))
            result = prepare(ledger, args, value)
            assert result.tombstone_count == 0 and all(
                row[-1] == 0 for row in saved(index)[1:]
            )
        else:
            # The existing full API still normalizes caller projection positions.
            value = replace(
                value,
                items=tuple(
                    replace(item, order_seq=100 + i)
                    for i, item in enumerate(value.items)
                ),
            )
            result = prepare(ledger, args, value)
            assert [item.order_seq for item in result.items] == list(range(5))

    asyncio.run(run())


def test_old_source_cannot_change_replacement_source_ledger(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        prepare(ledger, args, value)
        identity = args["identity"]
        target = SourceTarget(
            "other-origin", ("other", 3, "http://127.0.0.1:43212", "2.2.5")
        )
        decision = await challenge(identity, target)
        source = await identity.calibrate(
            target, never_fetch, decision="new", confirmation=decision.challenge_token
        )
        index.initialize(source)
        layout(index, source, ["msg_one"])
        fresh_args = {**args, "source": source}
        before = snapshot(kv, index)
        with pytest.raises(SourceIdentityError):
            existing(ledger, args, replace(value, complete=False))
        assert snapshot(kv, index) == before
        # The fresh namespace has no seeded root/parts: no authority by new source alone.
        fresh_value = replace(projection(fresh_args, PARTS), complete=False)
        with pytest.raises(OpenCodeIndexError):
            existing(ledger, fresh_args, fresh_value)

    asyncio.run(run())


def test_missing_saved_root_is_corruption_not_permission_to_reconstruct(tmp_path):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        prepare(ledger, args, value)
        edit(index, "DELETE FROM parts WHERE slot=0")
        before = snapshot(kv, index)
        with pytest.raises(OpenCodeIndexError) as caught:
            existing(ledger, args, replace(value, complete=False))
        assert caught.value.reason == "storage"
        assert snapshot(kv, index) == before
        with pytest.raises(SourceIdentityError):
            args["identity"].assert_current(args["source"])

    asyncio.run(run())


@pytest.mark.parametrize("root", ["hidden", "visible"])
def test_inconsistent_saved_root_hidden_flag_is_not_silently_repaired(tmp_path, root):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        if root == "visible":
            value = replace(
                value,
                items=(
                    replace(
                        value.items[0],
                        status="failed",
                        content={"kind": "error", "text": "Preserve"},
                    ),
                    *value.items[1:],
                ),
            )
        prepare(ledger, args, value)
        edit(index, "UPDATE parts SET hidden=1-hidden WHERE slot=0")
        before = snapshot(kv, index)
        with pytest.raises(OpenCodeIndexError) as caught:
            existing(ledger, args, replace(value, complete=False))
        assert caught.value.reason == "layout"
        assert snapshot(kv, index) == before
        args["identity"].assert_current(args["source"])

    asyncio.run(run())


def test_write_failure_rolls_back_header_and_parts_without_echoing_body(
    tmp_path, monkeypatch
):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        prepare(ledger, args, value)
        before = snapshot(kv, index)
        original = index._connect

        class Fault:
            def __init__(self):
                self.conn = original()

            def execute(self, *args):
                return self.conn.execute(*args)

            def executemany(self, *args):
                self.conn.executemany(*args)
                raise sqlite3.OperationalError("private-native-body")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.conn.__exit__(*args)

            def close(self):
                self.conn.close()

        monkeypatch.setattr(index, "_connect", Fault)
        with pytest.raises(OpenCodeIndexError) as caught:
            existing(ledger, args, replace(value, complete=False))
        assert caught.value.reason == "storage"
        assert "private-native-body" not in str(caught.value)
        assert caught.value.__context__ is None
        assert snapshot(kv, index) == before
        with pytest.raises(SourceIdentityError):
            args["identity"].assert_current(args["source"])

    asyncio.run(run())


@pytest.mark.parametrize("receipt_state", ["pending", "accepted"])
@pytest.mark.parametrize("operation", ["update", "reject"])
def test_nonempty_receipt_rows_are_neither_mutated_nor_claimed_as_new_ack(
    tmp_path, receipt_state, operation
):
    async def run():
        kv, index, ledger, args = await setup(tmp_path)
        value = projection(args, PARTS)
        first = prepare(ledger, args, value)
        journal = TimelineReceiptJournal(index, runtime_id=args["runtime_id"])
        attempt = journal.prepare_message(args["source"], "ses_one", "msg_one", first)
        if receipt_state == "accepted":
            assert journal.acknowledge(
                args["source"], attempt, 0, response(attempt)
            ) == {0}
        before = snapshot(kv, index)
        assert before[0]["receipts"]
        if operation == "reject":
            new_value = projection(args, PARTS + [tool(tool_id="tool_new")])
            with pytest.raises(OpenCodeIndexError):
                existing(ledger, args, replace(new_value, complete=False))
            assert snapshot(kv, index) == before
        else:
            changed = replace(
                value.items[1], content={"kind": "markdown", "text": "new body"}
            )
            partial = replace(value, items=(value.items[0], changed), complete=False)
            result = existing(ledger, args, partial)
            after = snapshot(kv, index)
            assert after[0]["receipts"] == before[0]["receipts"]
            assert after[0]["layouts"] == before[0]["layouts"]
            assert after[0]["presence"] == before[0]["presence"]
            assert result.revision > first.revision
            assert result.tombstone_count == 0
            assert result.representation_complete is False
        if receipt_state == "pending":
            journal.abandon(attempt)

    asyncio.run(run())
