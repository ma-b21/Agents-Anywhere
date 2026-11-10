from __future__ import annotations

import asyncio
import copy
import hashlib
import uuid
from dataclasses import replace

import pytest
from test_opencode_identity import MemoryKV, admitted

from connector.core.json_kv import JsonKeyValueStore
from connector.runtimes.opencode import checkpoints
from connector.runtimes.opencode.checkpoints import (
    CHECKPOINT_KEY,
    MAX_CHECKPOINT_SESSIONS,
    PROJECTION_UNITS,
    OpenCodeCheckpointError,
    ProjectionCheckpointStore,
)
from connector.runtimes.opencode.identity import SourceIdentityError

DIGESTS = {key: hashlib.sha256(key.encode()).hexdigest() for key in PROJECTION_UNITS}


def session(i):
    return "opencode-" + hashlib.sha256(str(i).encode()).hexdigest()


async def setup(kv=None):
    kv = kv or MemoryKV()
    identity, source, _ = await admitted(kv)
    return kv, identity, source, ProjectionCheckpointStore(kv, identity)


def test_intent_precedes_ack_and_partial_ack_keeps_exact_remaining_digest():
    async def run():
        kv, _, source, store = await setup()
        attempt = store.prepare(source, session(0), DIGESTS)
        row = kv.values[CHECKPOINT_KEY]["entries"][0]
        assert row["pending"] == DIGESTS and not row["acked"]
        assert store.acknowledge(source, attempt, frozenset({"meta", "source"}))
        row = kv.values[CHECKPOINT_KEY]["entries"][0]
        assert row["pending"] == {"state": DIGESTS["state"]}
        assert row["acked"] == {key: DIGESTS[key] for key in ("meta", "source")}
        assert store.acknowledge(source, attempt, frozenset({"state"}))
        assert kv.values[CHECKPOINT_KEY]["entries"][0]["pending"] == {}
        assert kv.values[CHECKPOINT_KEY]["entries"][0]["acked"] == DIGESTS

    asyncio.run(run())


def test_superseding_same_content_attempt_prevents_late_ack_aba():
    async def run():
        kv, _, source, store = await setup()
        first = store.prepare(source, session(0), DIGESTS)
        second = store.prepare(source, session(0), DIGESTS)
        assert first.attempt_id != second.attempt_id
        assert not store.acknowledge(source, first, PROJECTION_UNITS)
        assert kv.values[CHECKPOINT_KEY]["entries"][0]["acked"] == {}
        assert store.acknowledge(source, second, PROJECTION_UNITS)

    asyncio.run(run())


def test_reconstructing_store_does_not_write_replay_or_promote_pending():
    async def run():
        kv, identity, source, store = await setup()
        store.prepare(source, session(0), DIGESTS)
        before = copy.deepcopy(kv.values)
        writes = kv.writes
        fresh = ProjectionCheckpointStore(kv, identity)
        assert kv.values == before and kv.writes == writes
        attempt = fresh.prepare(source, session(0), DIGESTS)
        assert not kv.values[CHECKPOINT_KEY]["entries"][0]["acked"]
        assert attempt.attempt_id != before[CHECKPOINT_KEY]["entries"][0]["attempt"]

    asyncio.run(run())


def full_document(source, *, pending):
    return {
        "version": 1,
        "generation": source.generation,
        "entries": [
            {
                "sessionId": session(i),
                "attempt": f"{i:032x}",
                "pending": dict(DIGESTS) if pending else {},
                "acked": {} if pending else dict(DIGESTS),
            }
            for i in range(MAX_CHECKPOINT_SESSIONS)
        ],
    }


def test_pending_capacity_refuses_new_session_without_eviction_or_source_fence():
    async def run():
        kv, identity, source, store = await setup()
        kv.values[CHECKPOINT_KEY] = full_document(source, pending=True)
        before = copy.deepcopy(kv.values)
        with pytest.raises(OpenCodeCheckpointError) as caught:
            store.prepare(source, session(MAX_CHECKPOINT_SESSIONS), DIGESTS)
        assert caught.value.capacity and kv.values == before
        identity.assert_current(source)
        # Existing pending work can still recover at capacity.
        attempt = store.prepare(source, session(0), DIGESTS)
        assert store.acknowledge(source, attempt, PROJECTION_UNITS)

    asyncio.run(run())


def test_clean_lru_eviction_preserves_pending_and_never_exceeds_hard_count():
    async def run():
        kv, _, source, store = await setup()
        document = full_document(source, pending=False)
        document["entries"][0]["pending"] = dict(DIGESTS)
        kv.values[CHECKPOINT_KEY] = document
        store.prepare(source, session(MAX_CHECKPOINT_SESSIONS), DIGESTS)
        rows = kv.values[CHECKPOINT_KEY]["entries"]
        assert len(rows) == MAX_CHECKPOINT_SESSIONS
        assert rows[0]["sessionId"] == session(0)
        assert session(1) not in {row["sessionId"] for row in rows}
        assert rows[-1]["sessionId"] == session(MAX_CHECKPOINT_SESSIONS)

    asyncio.run(run())


def test_new_generation_replaces_only_its_journal_after_current_verified_prepare():
    async def run():
        kv, _, source, store = await setup()
        old = full_document(source, pending=True)
        old["generation"] = str(uuid.uuid4())
        kv.values[CHECKPOINT_KEY] = old
        store.prepare(source, session(5000), DIGESTS)
        assert kv.values[CHECKPOINT_KEY]["generation"] == source.generation
        assert len(kv.values[CHECKPOINT_KEY]["entries"]) == 1
        assert kv.values["unrelated"] == {"must": "survive"}

    asyncio.run(run())


@pytest.mark.parametrize("action", ["prepare", "acknowledge"])
def test_source_fence_before_operation_prevents_journal_write(action):
    async def run():
        kv, identity, source, store = await setup()
        attempt = store.prepare(source, session(0), DIGESTS)
        before = copy.deepcopy(kv.values)
        identity.fence()
        with pytest.raises(SourceIdentityError):
            if action == "prepare":
                store.prepare(source, session(0), DIGESTS)
            else:
                store.acknowledge(source, attempt, PROJECTION_UNITS)
        assert kv.values == before

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        [],
        "private-prompt",
        {},
        {"version": True, "generation": str(uuid.uuid4()), "entries": []},
        {"version": 1, "generation": "x" * 36, "entries": []},
        {"version": 1, "generation": str(uuid.uuid4()), "entries": [None]},
    ],
)
def test_bad_document_fences_without_overwrite_or_payload_exception_context(bad):
    async def run():
        kv, identity, source, store = await setup()
        kv.values[CHECKPOINT_KEY] = copy.deepcopy(bad)
        with pytest.raises(OpenCodeCheckpointError) as caught:
            store.prepare(source, session(0), DIGESTS)
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert "private-prompt" not in repr(caught.value)
        assert kv.values[CHECKPOINT_KEY] == bad
        with pytest.raises(SourceIdentityError):
            identity.assert_current(source)

    asyncio.run(run())


@pytest.mark.parametrize("invalid_value", [None, 42, [], "private-prompt"])
def test_real_json_kv_non_object_owned_value_is_not_mistaken_for_absence(
    tmp_path, invalid_value
):
    async def run():
        kv, _, source, store = await setup(JsonKeyValueStore(tmp_path / "kv.json"))
        document = kv.read_document()
        document["values"][CHECKPOINT_KEY] = invalid_value
        kv.write_document(document)
        with pytest.raises(OpenCodeCheckpointError):
            store.prepare(source, session(0), DIGESTS)
        assert kv.read_document()["values"][CHECKPOINT_KEY] == invalid_value

    asyncio.run(run())


@pytest.mark.parametrize("change", ["digest", "unit", "duplicate", "attempt", "extra"])
def test_invalid_row_is_rejected_before_any_progress(change):
    async def run():
        kv, _, source, store = await setup()
        store.prepare(source, session(0), DIGESTS)
        document = kv.values[CHECKPOINT_KEY]
        row = document["entries"][0]
        if change == "digest":
            row["pending"]["meta"] = "private-prompt"
        elif change == "unit":
            row["acked"]["unknown"] = "a" * 64
        elif change == "duplicate":
            document["entries"].append(copy.deepcopy(row))
        elif change == "attempt":
            row["attempt"] = "a"
        else:
            row["extra"] = "secret"
        before = copy.deepcopy(kv.values)
        with pytest.raises(OpenCodeCheckpointError):
            store.prepare(source, session(0), DIGESTS)
        assert kv.values == before

    asyncio.run(run())


def test_byte_limit_rejects_intent_without_partial_write_or_false_ack(monkeypatch):
    async def run():
        kv, identity, source, store = await setup()
        before = copy.deepcopy(kv.values)
        monkeypatch.setattr(checkpoints, "MAX_CHECKPOINT_BYTES", 128)
        with pytest.raises(OpenCodeCheckpointError) as caught:
            store.prepare(source, session(0), DIGESTS)
        assert caught.value.capacity and kv.values == before
        identity.assert_current(source)

    asyncio.run(run())


@pytest.mark.parametrize("when", ["get", "set", "after_write"])
def test_storage_failures_are_sticky_and_sanitized_including_write_succeeded_but_receipt_lost(
    when,
):
    async def run():
        kv, identity, source, store = await setup()
        if when == "get":
            kv.get_error = True
        elif when == "set":
            kv.set_error = True
        else:
            original = kv.set

            def persisted_then_error(key, value):
                original(key, value)
                raise OSError("private-prompt secret")

            kv.set = persisted_then_error
        with pytest.raises(OpenCodeCheckpointError) as caught:
            store.prepare(source, session(0), DIGESTS)
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        kv.get_error = kv.set_error = False
        with pytest.raises(OpenCodeCheckpointError):
            store.prepare(source, session(0), DIGESTS)
        with pytest.raises(SourceIdentityError):
            identity.assert_current(source)
        if when == "after_write":
            assert not kv.values[CHECKPOINT_KEY]["entries"][0]["acked"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "update",
    [
        {"generation": str(uuid.uuid4())},
        {"attempt_id": "0" * 32},
        {"session_id": session(1)},
        {"digests": ()},
        {"digests": (("meta", "f" * 64),) * 3},
        {"digests": ("bad",) * 3},
    ],
)
def test_stale_or_malformed_attempt_cannot_advance_facts(update):
    async def run():
        kv, _, source, store = await setup()
        attempt = store.prepare(source, session(0), DIGESTS)
        before = copy.deepcopy(kv.values)
        assert not store.acknowledge(
            source, replace(attempt, **update), PROJECTION_UNITS
        )
        assert kv.values == before

    asyncio.run(run())


def test_read_only_anchor_check_does_not_add_unacknowledged_anchor():
    async def run():
        kv, identity, source, _ = await setup()
        before = copy.deepcopy(kv.values)
        identity.assert_anchor(source, "ses_new", 1000.125)
        assert kv.values == before
        await identity.record_anchor_after_ack(source, "ses_new", 1000.125)
        before = copy.deepcopy(kv.values)
        identity.assert_anchor(source, "ses_new", 1000.125)
        assert kv.values == before
        with pytest.raises(SourceIdentityError):
            identity.assert_anchor(source, "ses_new", 1000)
        assert kv.values == before

    asyncio.run(run())
