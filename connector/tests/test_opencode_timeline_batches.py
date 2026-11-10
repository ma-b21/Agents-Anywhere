from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from dataclasses import FrozenInstanceError, replace

import pytest
from test_opencode_timeline import tool
from test_opencode_timeline_parts import prepare, projection, setup

from connector.runtime_protocol import timeline_content_hash
from connector.runtime_protocol.ingest_receipt import strict_ingest_request
from connector.runtimes.opencode import timeline_batches as module
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.timeline_batches import plan_message_batches
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY


def plan(value, args):
    return plan_message_batches(value, **args)


def flatten(batches):
    return [
        item
        for batch in batches
        for unit in batch.notifications()
        for item in unit["params"]["items"]
    ]


def test_plan_preserves_scope_revision_digest_and_strict_partial_wire(tmp_path):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        batches = plan(value, args)
        assert len(batches) == 1
        batch = batches[0]
        notification = batch.notifications()[0]
        assert notification["method"] == "timeline.sync"
        params = notification["params"]
        assert params["complete"] is False
        assert params["sessionId"] == value.session_id
        assert params["runtime"] == "opencode" and params["runtimeId"] == "rti_parts"
        assert params["externalSessionId"] == "ses_one"
        assert strict_ingest_request([notification]) == json.loads(batch.payload)
        assert batch.digest == hashlib.sha256(batch.payload).hexdigest()
        assert [item["id"] for item in flatten(batches)] == [
            item.id for item in value.items
        ]
        assert [(ref.item_id, ref.revision, ref.digest) for ref in batch.units[0]] == [
            (item.id, value.revision, PartLedger._digest(item)) for item in value.items
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "parts,counts", [(99, [100]), (100, [100, 1]), (205, [100, 100, 6])]
)
def test_notification_item_count_boundary(tmp_path, parts, counts):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(
            ledger,
            args,
            projection(args, [tool(tool_id=f"tool_{i}") for i in range(parts)]),
        )
        batches = plan(value, args)
        assert len(batches) == 1
        assert [len(unit) for unit in batches[0].units] == counts
        assert [item["orderSeq"] for item in flatten(batches)] == list(range(parts + 1))

    asyncio.run(run())


def test_utf8_escaped_large_parts_split_both_budgets_without_loss(tmp_path):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        text = '汉字"\\\n' * 3000
        value = prepare(
            ledger,
            args,
            projection(args, [{"type": "text", "text": text} for _ in range(40)]),
        )
        batches = plan(value, args)
        assert len(batches) >= 3
        for batch in batches:
            assert len(batch.payload) <= 512 * 1024
            assert len(batch.units) <= 100
            strict_ingest_request(batch.notifications())
            for notification in batch.notifications():
                items = notification["params"]["items"]
                assert 1 <= len(items) <= 100
                size = len(
                    json.dumps(
                        items, ensure_ascii=False, separators=(",", ":")
                    ).encode()
                )
                assert size + len(items) * 256 <= 500 * 1024
        actual = flatten(batches)
        assert [item["id"] for item in actual] == [item.id for item in value.items]
        assert all(item["content"]["text"] == text for item in actual[1:])

    asyncio.run(run())


def test_plan_bytes_and_receipt_mapping_are_detached(tmp_path):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        batch = plan(value, args)[0]
        before, digest, units = batch.payload, batch.digest, batch.units
        value.items[1].content["output"] = "changed after planning"
        changed = batch.notifications()
        changed[0]["params"]["items"][1]["content"]["output"] = "changed host input"
        changed.append({"method": "bad"})
        assert (
            batch.payload == before and batch.digest == digest and batch.units == units
        )
        assert "changed" not in batch.payload.decode()
        with pytest.raises(FrozenInstanceError):
            batch.units[0][0].revision = 99
        assert len(batch.notifications()) == 1

    asyncio.run(run())


def test_partial_and_removed_part_flags_are_not_discarded(tmp_path):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        removed = prepare(ledger, args, projection(args))
        items = flatten(plan(removed, args))
        assert len(items) == 2 and items[1]["source"]["itemType"] == "removed"
        assert items[1]["content"][PROJECTION_CONTENT_KEY]["hidden"]
        partial = prepare(ledger, args, projection(args, [{"type": "unsupported"}]))
        items = flatten(plan(partial, args))
        assert len(items) == 1
        assert items[0]["content"][PROJECTION_CONTENT_KEY]["partial"]
        assert items[0]["content"]["text"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "hidden_tool",
        "nonempty_root",
        "partial_hidden_root",
        "incomplete_removed",
        "tombstone_count",
        "wrong_role",
        "visible_removed",
        "missing_hash",
    ],
)
def test_canonical_hidden_and_removed_shapes_cannot_be_forged(tmp_path, kind):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        if kind in ("incomplete_removed", "visible_removed"):
            value = prepare(ledger, args, projection(args))
        value = copy.deepcopy(value)
        items = list(value.items)
        if kind == "hidden_tool":
            items[1].content[PROJECTION_CONTENT_KEY]["hidden"] = True
        elif kind == "nonempty_root":
            items[0].content["text"] = "must not be hidden"
        elif kind == "partial_hidden_root":
            items[0].content[PROJECTION_CONTENT_KEY].update(
                partial=True, gap="oversized_item"
            )
            value = replace(value, representation_complete=False)
        elif kind == "incomplete_removed":
            value = replace(value, representation_complete=False)
        elif kind == "tombstone_count":
            value = replace(value, tombstone_count=1)
        elif kind == "wrong_role":
            items[1] = replace(items[1], role="assistant")
        elif kind == "visible_removed":
            items[1].content[PROJECTION_CONTENT_KEY]["hidden"] = False
        # Recompute hashes to prove rejection is semantic, not just stale hash.
        items = [
            replace(
                item,
                content_hash=timeline_content_hash(
                    item.type, item.status, item.role, item.content
                ),
            )
            for item in items
        ]
        if kind == "missing_hash":
            items[1] = replace(items[1], content_hash=None)
        value = replace(value, items=tuple(items))
        with pytest.raises(OpenCodeProtocolError) as caught:
            plan(value, args)
        assert caught.value.__context__ is None and caught.value.__cause__ is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "session",
        "revision_bool",
        "empty",
        "list",
        "complete_bool",
        "tombstone_bool",
        "size",
        "duplicate",
        "order",
        "negative_order",
        "wrong_revision",
        "missing_root",
        "runtime",
        "native",
        "message",
        "generation",
        "content_type",
        "nonfinite",
        "status",
        "source_extras",
        "bad_derived",
        "wrong_identity",
        "hash",
        "flags",
    ],
)
def test_bad_input_or_tail_rejected_atomically_without_raw_exception_chain(
    tmp_path, kind
):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        value = copy.deepcopy(value)
        tail = value.items[-1]
        if kind == "session":
            value = replace(value, session_id="wrong")
        elif kind == "revision_bool":
            value = replace(value, revision=True)
        elif kind == "empty":
            value = replace(value, items=())
        elif kind == "list":
            value = replace(value, items=list(value.items))
        elif kind == "complete_bool":
            value = replace(value, representation_complete=1)
        elif kind == "tombstone_bool":
            value = replace(value, tombstone_count=False)
        elif kind == "size":
            value = replace(value, canonical_bytes=3 * 1024 * 1024)
        elif kind == "duplicate":
            value = replace(value, items=value.items + (tail,))
        elif kind in ("order", "negative_order"):
            tail = replace(tail, order_seq=0 if kind == "order" else -1)
        elif kind == "wrong_revision":
            tail = replace(tail, revision=value.revision + 1)
        elif kind == "missing_root":
            value = replace(value, items=(tail,))
        elif kind == "runtime":
            tail.source["runtimeId"] = "rti_wrong"
        elif kind == "native":
            tail.source["sessionId"] = "ses_wrong"
        elif kind == "message":
            tail.source["itemId"] = "msg_wrong"
        elif kind == "generation":
            tail.content[PROJECTION_CONTENT_KEY]["sourceGeneration"] = "wrong"
        elif kind == "content_type":
            tail = replace(tail, content=[])
        elif kind == "nonfinite":
            tail.content["bad"] = float("nan")
        elif kind == "status":
            tail = replace(tail, status="hidden")
        elif kind == "source_extras":
            tail.source["untrusted"] = "synthetic-secret"
        elif kind == "bad_derived":
            tail.source["derivedKey"] = "synthetic-secret"
        elif kind == "wrong_identity":
            tail.source["derivedKey"] = '["tool","tool_other"]'
        elif kind == "hash":
            tail = replace(tail, content_hash="wrong")
        else:
            tail.content[PROJECTION_CONTENT_KEY]["hidden"] = 1
        if (
            isinstance(value.items, tuple)
            and value.items
            and value.items[-1].id == tail.id
        ):
            value = replace(value, items=value.items[:-1] + (tail,))
        with pytest.raises(OpenCodeProtocolError) as caught:
            plan(value, args)
        assert "synthetic-secret" not in str(caught.value)
        assert caught.value.__context__ is None and caught.value.__cause__ is None

    asyncio.run(run())


def test_actual_aggregate_budget_does_not_trust_claimed_prepared_size(tmp_path):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(
            ledger,
            args,
            projection(args, [{"type": "text", "text": "small"} for _ in range(30)]),
        )
        items = [value.items[0]]
        for item in value.items[1:]:
            content = {**item.content, "text": "x" * 80_000}
            items.append(
                replace(
                    item,
                    content=content,
                    content_hash=timeline_content_hash(
                        item.type, item.status, item.role, content
                    ),
                )
            )
        value = replace(value, items=tuple(items), canonical_bytes=2)
        with pytest.raises(OpenCodeProtocolError):
            plan(value, args)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["adjacent_block", "misaligned_root"])
def test_prepared_order_stays_within_its_aligned_message_block(tmp_path, kind):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        if kind == "adjacent_block":
            items = (value.items[0], replace(value.items[1], order_seq=1026))
        else:
            items = tuple(
                replace(item, order_seq=item.order_seq + 1) for item in value.items
            )
        with pytest.raises(OpenCodeProtocolError):
            plan(replace(value, items=items), args)

    asyncio.run(run())


def test_item_plan_and_impossible_request_budgets_fail_explicitly(
    tmp_path, monkeypatch
):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(ledger, args, projection(args, [tool(tool_id="tool_a")]))
        original = value.items[1]
        content = {**original.content, "output": "x" * (128 * 1024)}
        large = replace(
            original,
            content=content,
            content_hash=timeline_content_hash(
                original.type, original.status, original.role, content
            ),
        )
        with pytest.raises(OpenCodeProtocolError):
            plan(replace(value, items=(value.items[0], large)), args)
        with monkeypatch.context() as patch:
            patch.setattr(module, "MAX_PLAN_BYTES", 20)
            with pytest.raises(OpenCodeProtocolError):
                plan(value, args)
        with monkeypatch.context() as patch:
            patch.setattr(module, "MAX_STRICT_INGEST_BYTES", 20)
            with pytest.raises(OpenCodeProtocolError):
                plan(value, args)

    asyncio.run(run())


def test_request_notification_cap_splits_without_changing_unit_mapping(
    tmp_path, monkeypatch
):
    async def run():
        _, _, ledger, args = await setup(tmp_path)
        value = prepare(
            ledger,
            args,
            projection(args, [tool(tool_id=f"tool_{i}") for i in range(205)]),
        )
        monkeypatch.setattr(module, "MAX_STRICT_INGEST_ITEMS", 1)
        batches = plan(value, args)
        assert len(batches) == 3 and all(len(batch.units) == 1 for batch in batches)
        assert [item["id"] for item in flatten(batches)] == [
            item.id for item in value.items
        ]

    asyncio.run(run())
