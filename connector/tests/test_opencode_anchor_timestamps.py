from __future__ import annotations

import asyncio
import copy

import pytest
from test_opencode_identity import (
    OTHER_TARGET,
    OWNER,
    SOURCE_IDENTITY_KEY,
    TARGET,
    MemoryKV,
    admitted,
    challenge,
    store,
)

from connector.core.json_kv import JsonKeyValueStore
from connector.runtimes.opencode.identity import (
    SourceIdentityError,
    SourceProbeError,
    SourceStorageError,
    SourceTarget,
)


def test_fractional_anchor_round_trip_and_cold_probe(tmp_path):
    async def run():
        path = tmp_path / "fractional-anchor.json"
        kv = JsonKeyValueStore(path)
        identity, source, _ = await admitted(kv)
        created = 1700000000000.125
        await identity.record_anchor_after_ack(source, "ses_fractional", created)
        await identity.record_inventory_acked(source)
        saved = kv.get(SOURCE_IDENTITY_KEY)
        assert saved["version"] == 2
        assert saved["anchors"] == [{"id": "ses_fractional", "created": created}]
        calls = []

        async def fetch(native_id):
            calls.append(native_id)
            return {"id": native_id, "time": {"created": created}}

        resumed = store(JsonKeyValueStore(path))
        verified = await resumed.calibrate(OTHER_TARGET, fetch)
        assert verified.generation == source.generation
        assert calls == ["ses_fractional"]
        assert resumed.session_id(verified, "ses_fractional") == identity.session_id(
            source, "ses_fractional"
        )

    asyncio.run(run())


@pytest.mark.parametrize("observed", [1000, 1000.126, 1001])
def test_fractional_mismatch_is_never_truncated_into_a_match(observed):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        await identity.record_anchor_after_ack(source, "ses_fractional", 1000.125)
        await identity.record_inventory_acked(source)

        async def fetch(native_id):
            return {"id": native_id, "time": {"created": observed}}

        resumed = store(kv)
        with pytest.raises(SourceIdentityError) as caught:
            await resumed.calibrate(OTHER_TARGET, fetch)
        assert caught.value.allowed_decisions == ("continue", "new")
        assert kv.get(SOURCE_IDENTITY_KEY)["generation"] == source.generation
        assert kv.get(SOURCE_IDENTITY_KEY)["anchors"][0]["created"] == 1000.125

    asyncio.run(run())


def test_integer_and_integral_float_are_the_same_json_numeric_value():
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        await identity.record_anchor_after_ack(source, "ses_anchor", 1000)
        await identity.record_inventory_acked(source)

        async def fetch(native_id):
            return {"id": native_id, "time": {"created": 1000.0}}

        assert (
            await store(kv).calibrate(OTHER_TARGET, fetch)
        ).generation == source.generation

    asyncio.run(run())


def test_v1_integer_storage_is_read_without_write_and_migrated_without_identity_loss():
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        await identity.record_anchor_after_ack(source, "ses_anchor", 1000)
        await identity.record_inventory_acked(source)
        saved = copy.deepcopy(kv.values[SOURCE_IDENTITY_KEY])
        saved["version"] = 1
        kv.values[SOURCE_IDENTITY_KEY] = saved
        writes = kv.writes
        resumed = store(kv)
        assert kv.writes == writes and kv.values[SOURCE_IDENTITY_KEY] == saved

        async def fetch(native_id):
            return {"id": native_id, "time": {"created": 1000}}

        verified = await resumed.calibrate(TARGET, fetch)
        assert verified.generation == source.generation
        current = kv.get(SOURCE_IDENTITY_KEY)
        assert current["version"] == 2
        assert current["anchors"] == saved["anchors"]
        assert current["inventoryAcked"] is True
        assert current["owner"] == OWNER
        assert kv.values["unrelated"] == {"must": "survive"}

    asyncio.run(run())


def test_v1_cannot_smuggle_fractional_anchors():
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        await identity.record_anchor_after_ack(source, "ses_fractional", 1000.125)
        kv.values[SOURCE_IDENTITY_KEY]["version"] = 1
        error = await challenge(store(kv))
        assert error.allowed_decisions == ("new",)

    asyncio.run(run())


def test_v1_migration_storage_failure_fences_without_replacing_saved_state():
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        await identity.record_anchor_after_ack(source, "ses_anchor", 1000)
        await identity.record_inventory_acked(source)
        kv.values[SOURCE_IDENTITY_KEY]["version"] = 1
        before = copy.deepcopy(kv.values)
        resumed = store(kv)
        kv.set_error = True

        async def fetch(native_id):
            return {"id": native_id, "time": {"created": 1000}}

        with pytest.raises(SourceStorageError) as caught:
            await resumed.calibrate(TARGET, fetch)
        assert kv.values == before
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        with pytest.raises(SourceStorageError):
            resumed.assert_current(source)

    asyncio.run(run())


@pytest.mark.parametrize(
    "created", [True, None, "1000.125", -0.125, float("nan"), float("inf"), 10**1000]
)
def test_invalid_fractional_anchor_fails_without_changing_verified_source(created):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        before = kv.get(SOURCE_IDENTITY_KEY)
        with pytest.raises(SourceIdentityError) as caught:
            await identity.record_anchor_after_ack(source, "ses_anchor", created)
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert kv.get(SOURCE_IDENTITY_KEY) == before
        identity.assert_current(source)

    asyncio.run(run())


@pytest.mark.parametrize("observed", [True, float("nan"), float("inf"), 10**1000])
def test_invalid_probe_number_is_failed_probe_not_missing_or_new_source(observed):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        await identity.record_anchor_after_ack(source, "ses_fractional", 1000.125)
        await identity.record_inventory_acked(source)

        async def fetch(native_id):
            return {"id": native_id, "time": {"created": observed}}

        with pytest.raises(SourceProbeError):
            await store(kv).calibrate(OTHER_TARGET, fetch)
        assert kv.get(SOURCE_IDENTITY_KEY)["generation"] == source.generation

    asyncio.run(run())


def test_process_pid_stays_integer_only():
    with pytest.raises(SourceIdentityError):
        SourceTarget(
            TARGET.logical_source,
            ("instance", 123.5, "http://127.0.0.1:43210", "2.2.5"),
        )
