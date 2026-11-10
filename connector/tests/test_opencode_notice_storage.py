from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from test_opencode_identity import (
    OTHER_TARGET,
    MemoryKV,
    admitted,
    challenge,
    never_fetch,
)

from connector.core.json_kv import JsonKeyValueStore
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.notice_storage import (
    BudgetedNoticeStore,
    NoticeStorageLimits,
    OpenCodeNoticeStorageError,
)


def key(number=0):
    return "opencode.notices." + f"{number:064x}"


async def setup(tmp_path, *, limits=None):
    kv = JsonKeyValueStore(tmp_path / "runtime-kv.json")
    identity, source, _ = await admitted(kv)
    return (
        kv,
        identity,
        source,
        BudgetedNoticeStore(kv, identity, source, limits=limits),
    )


def size(value):
    return len(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    )


def assert_safe(error):
    assert "PRIVATE" not in str(error)
    assert error.__context__ is None and error.__cause__ is None


def test_real_kv_preserves_other_facts_detaches_values_and_holds_original_lock(
    tmp_path, monkeypatch
):
    async def run():
        kv, identity, source, store = await setup(tmp_path)
        kv.set("other-runtime", {"keep": [1, 2]})
        original_read, original_write = kv.read_document, kv.write_document
        reads = writes = 0

        def read():
            nonlocal reads
            assert kv._lock._is_owned()
            reads += 1
            return original_read()

        def write(document):
            nonlocal writes
            assert kv._lock._is_owned()
            writes += 1
            original_write(document)

        monkeypatch.setattr(kv, "read_document", read)
        monkeypatch.setattr(kv, "write_document", write)
        assert store.get(key()) is None
        value = {"payload": ["中文", True, None]}
        store.set(key(), value)
        value["payload"].clear()
        detached = store.get(key())
        detached["payload"].append("changed")
        assert store.get(key()) == {"payload": ["中文", True, None]}
        assert kv.get("other-runtime") == {"keep": [1, 2]}
        assert reads >= 5 and writes == 1
        identity.assert_current(source)

    asyncio.run(run())


def test_replacement_uses_exact_utf8_value_budget_not_old_plus_new(tmp_path):
    async def run():
        value = {"text": "中文"}
        limit = size(value)
        kv, identity, source, store = await setup(
            tmp_path,
            limits=NoticeStorageLimits(max_item_bytes=limit, max_total_bytes=2 * limit),
        )
        store.set(key(), value)
        store.set(key(1), value)
        store.set(key(), value)
        before = kv.path.read_bytes()
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            store.set(key(2), {})
        assert caught.value.capacity
        assert_safe(caught.value)
        assert kv.path.read_bytes() == before
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            store.set(key(), {"text": "中文!"})
        assert caught.value.capacity and kv.path.read_bytes() == before
        identity.assert_current(source)
        store.set(key(), {})
        store.set(key(2), {})
        assert store.get(key(2)) == {}

    asyncio.run(run())


def test_real_default_key_limit_includes_old_generations_and_restart(tmp_path):
    async def run():
        kv, identity, source, store = await setup(tmp_path)
        document = kv.read_document()
        document["values"].update(
            {key(i): {"generation": f"old-{i}"} for i in range(1024)}
        )
        kv.write_document(document)
        store = BudgetedNoticeStore(kv, identity, source)
        before = kv.path.read_bytes()
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            store.set(key(1024), {})
        assert caught.value.capacity and kv.path.read_bytes() == before
        store.set(key(17), {"generation": "same-identity"})
        assert (
            len(
                [
                    k
                    for k in kv.read_document()["values"]
                    if k.startswith("opencode.notices.")
                ]
            )
            == 1024
        )
        identity.assert_current(source)
        # Reconstructing a handle does not reset the all-generation count.
        again = BudgetedNoticeStore(kv, identity, source)
        with pytest.raises(OpenCodeNoticeStorageError):
            again.set(key(1025), {})
        identity.fence()
        request = await challenge(identity, OTHER_TARGET)
        new_source = await identity.calibrate(
            OTHER_TARGET,
            never_fetch,
            decision="new",
            confirmation=request.challenge_token,
        )
        assert new_source.generation != source.generation
        new_generation = BudgetedNoticeStore(kv, identity, new_source)
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            new_generation.set(key(1026), {})
        assert caught.value.capacity
        assert all(new_generation.get(key(i)) is not None for i in (0, 17, 1023))

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["bad_suffix", "non_object", "nan", "surrogate", "depth"]
)
def test_corrupt_reserved_entries_fail_closed_without_erasing_facts(tmp_path, kind):
    async def run():
        kv, identity, source, store = await setup(tmp_path)
        reserved = key()
        value = {"private": "PRIVATE_BODY"}
        if kind == "bad_suffix":
            reserved += "BAD"
        elif kind == "non_object":
            value = ["PRIVATE_BODY"]
        elif kind == "nan":
            value["bad"] = float("nan")
        elif kind == "surrogate":
            # Keep escaped Unicode in the physical JSON writer.
            value = {"bad": "\ud800"}
        else:
            for _ in range(65):
                value = {"nested": value}
        if kind == "surrogate":
            document = kv.read_document()
            document["values"][reserved] = value
            # Mechanical JSON fixture encoding, written via the normal KV hook.
            # JsonKV's UTF-8 writer rightly refuses a lone surrogate, so emulate
            # a valid UTF-8 file with an escaped surrogate via a read hook below.
            original_read = kv.read_document
            kv.read_document = lambda: document
            before = kv.path.read_bytes()
        else:
            document = kv.read_document()
            document["values"][reserved] = value
            kv.write_document(document)
            before = kv.path.read_bytes()
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            store.get(key(1))
        assert not caught.value.capacity
        assert_safe(caught.value)
        assert kv.path.read_bytes() == before
        with pytest.raises(SourceIdentityError):
            identity.assert_current(source)
        if kind == "surrogate":
            kv.read_document = original_read

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["read", "write"])
def test_io_failure_is_sanitized_and_source_fenced(tmp_path, monkeypatch, operation):
    async def run():
        kv, identity, source, store = await setup(tmp_path)
        before = kv.path.read_bytes()

        def fail(*_):
            raise OSError("PRIVATE_PATH PRIVATE_BODY")

        monkeypatch.setattr(
            kv, "read_document" if operation == "read" else "write_document", fail
        )
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            store.set(key(), {"payload": "PRIVATE_BODY"})
        assert not caught.value.capacity
        assert_safe(caught.value)
        assert kv.path.read_bytes() == before
        with pytest.raises(SourceIdentityError):
            identity.assert_current(source)

    asyncio.run(run())


def test_existing_over_capacity_rejects_load_without_truncation_or_source_fence(
    tmp_path,
):
    async def run():
        kv, identity, source, store = await setup(tmp_path)
        store.set(key(), {"payload": "PRIVATE_BODY"})
        before = kv.path.read_bytes()
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            BudgetedNoticeStore(
                kv, identity, source, limits=NoticeStorageLimits(max_total_bytes=1)
            )
        assert caught.value.capacity and kv.path.read_bytes() == before
        identity.assert_current(source)

    asyncio.run(run())


@pytest.mark.parametrize("field", ["max_keys", "max_item_bytes", "max_total_bytes"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, 10**9])
def test_limits_only_allow_bounded_positive_integers(field, value):
    with pytest.raises(ValueError):
        replace(NoticeStorageLimits(), **{field: value})


def test_only_original_real_kv_and_verified_source_owner_can_be_injected(tmp_path):
    async def run():
        kv, identity, source, store = await setup(tmp_path)
        with pytest.raises(TypeError):
            BudgetedNoticeStore(MemoryKV(), identity, source)
        with pytest.raises(ValueError):
            store.assert_binding(JsonKeyValueStore(kv.path), identity, source)
        with pytest.raises(ValueError):
            store.assert_binding(kv, identity, replace(source))
        store.assert_binding(kv, identity, source)

    asyncio.run(run())


def test_default_four_mib_items_and_sixteen_mib_aggregate_are_exact_limits(tmp_path):
    async def run():
        kv, identity, source, store = await setup(tmp_path)
        value = {"text": "x" * (4 * 1024 * 1024 - size({"text": ""}))}
        assert size(value) == 4 * 1024 * 1024
        for index in range(4):
            store.set(key(index), value)
        before = kv.path.read_bytes()
        with pytest.raises(OpenCodeNoticeStorageError) as caught:
            store.set(key(4), {})
        assert caught.value.capacity and kv.path.read_bytes() == before
        identity.assert_current(source)
        store.set(key(), {"text": "small"})
        store.set(key(4), {})
        assert store.get(key(4)) == {}

    asyncio.run(run())
