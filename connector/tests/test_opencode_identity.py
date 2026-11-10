from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections.abc import Mapping
from typing import Any

import pytest

from connector.core.json_kv import JsonKeyValueStore
from connector.runtimes.opencode.identity import (
    MAX_SOURCE_ANCHORS,
    SOURCE_IDENTITY_KEY,
    SourceIdentityError,
    SourceIdentityStore,
    SourceProbeError,
    SourceStorageError,
    SourceTarget,
)

TARGET = SourceTarget(
    "registration:D:/测试/opencode/service.json",
    ("startup-id", 123, "http://127.0.0.1:43210", "2.2.5"),
)
OTHER_TARGET = SourceTarget(
    TARGET.logical_source,
    ("next-startup-id", 124, "http://127.0.0.1:43211", "2.2.5"),
)
OWNER = "connector-id/opencode-runtime-id"


class MemoryKV:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {"unrelated": {"must": "survive"}}
        self.get_error = False
        self.set_error = False
        self.writes = 0

    def get(self, key: str) -> Mapping[str, Any] | None:
        if self.get_error:
            raise OSError("synthetic-secret storage exception")
        return copy.deepcopy(self.values.get(key))

    def set(self, key: str, value: Mapping[str, Any]) -> None:
        if self.set_error:
            raise OSError("synthetic-secret storage exception")
        self.writes += 1
        self.values[key] = copy.deepcopy(value)


async def never_fetch(native_id: str) -> None:
    raise AssertionError("unexpected native probe")


def store(kv: Any, *, owner: str = OWNER) -> SourceIdentityStore:
    return SourceIdentityStore(kv, owner=owner)


async def challenge(identity, target=TARGET, **kwargs):
    with pytest.raises(SourceIdentityError) as caught:
        await identity.calibrate(target, never_fetch, **kwargs)
    error = caught.value
    assert error.code == "source_continuity_unverified"
    assert error.challenge_token
    assert error.__context__ is None
    assert error.__cause__ is None
    return error


async def admitted(kv, target=TARGET):
    identity = store(kv)
    request = await challenge(identity, target)
    verified = await identity.calibrate(
        target,
        never_fetch,
        decision="new",
        confirmation=request.challenge_token,
    )
    return identity, verified, request.challenge_token


async def anchored(kv, anchors=("ses_first", "ses_second")):
    identity, verified, token = await admitted(kv)
    for index, native_id in enumerate(anchors):
        await identity.record_anchor_after_ack(verified, native_id, 1000 + index)
    await identity.record_inventory_acked(verified)
    return identity, verified, token


def assert_sanitized(error):
    assert "synthetic-secret" not in str(error)
    assert error.__context__ is None
    assert error.__cause__ is None


@pytest.mark.parametrize("prior_acked", [False, True])
def test_inventory_guard_runs_after_identity_lock_wait_without_rolling_back_facts(
    prior_acked,
):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        if prior_acked:
            await identity.record_inventory_acked(source)
        await identity._lock.acquire()
        valid = True
        calls = []

        def guard():
            calls.append(identity._lock.locked())
            if not valid:
                raise RuntimeError("synthetic guard revocation")

        task = asyncio.create_task(identity.record_inventory_acked(source, guard=guard))
        await asyncio.sleep(0)
        assert not calls
        valid = False
        writes = kv.writes
        identity._lock.release()
        with pytest.raises(RuntimeError, match="guard revocation"):
            await task
        assert calls == [True] and kv.writes == writes
        assert kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"] is prior_acked
        identity.assert_current(source)

    asyncio.run(run())


@pytest.mark.parametrize("result", [True, 1, "done", [], object()])
def test_inventory_guard_rejects_non_none_results_before_writing(result):
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        writes = kv.writes
        with pytest.raises(TypeError, match="synchronous guard"):
            await identity.record_inventory_acked(source, guard=lambda: result)
        assert kv.writes == writes
        assert not kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"]

    asyncio.run(run())


def test_inventory_guard_closes_coroutine_and_rechecks_source_after_callback():
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)

        async def accidentally_async():
            pytest.fail("Guard must never be awaited")

        coroutine = accidentally_async()
        with pytest.raises(TypeError, match="synchronous guard"):
            await identity.record_inventory_acked(source, guard=lambda: coroutine)
        assert coroutine.cr_frame is None
        writes = kv.writes
        with pytest.raises(SourceIdentityError):
            await identity.record_inventory_acked(source, guard=identity.fence)
        assert kv.writes == writes
        assert not kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"]

    asyncio.run(run())


def test_inventory_guard_rejects_noncallable_and_accepts_synchronous_none():
    async def run():
        kv = MemoryKV()
        identity, source, _ = await admitted(kv)
        with pytest.raises(TypeError, match="synchronous guard"):
            await identity.record_inventory_acked(source, guard=42)
        assert not kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"]
        await identity.record_inventory_acked(source, guard=lambda: None)
        assert kv.values[SOURCE_IDENTITY_KEY]["inventoryAcked"]

    asyncio.run(run())


def test_first_source_requires_new_and_persists_stable_confirmation():
    async def run():
        kv = MemoryKV()
        identity = store(kv)
        first = await challenge(identity)
        assert first.allowed_decisions == ("new",)
        assert "sourceDecision=new" in str(first)
        assert f"sourceConfirmation={first.challenge_token}" in str(first)
        assert TARGET.logical_source not in str(first)
        for decision, token in [
            ("none", None),
            ("continue", first.challenge_token),
            ("new", "f" * 64),
        ]:
            retry = await challenge(identity, decision=decision, confirmation=token)
            assert retry.challenge_token == first.challenge_token
        restarted = await challenge(store(kv))
        assert restarted.challenge_token == first.challenge_token
        assert kv.writes == 1
        assert kv.values[SOURCE_IDENTITY_KEY]["generation"] is None
        assert kv.values["unrelated"] == {"must": "survive"}

    asyncio.run(run())


def test_new_confirmation_is_atomic_and_restart_before_inventory_ack_is_idempotent():
    async def run():
        kv = MemoryKV()
        identity, verified, token = await admitted(kv)
        assert uuid.UUID(verified.generation).version == 4
        assert kv.writes == 2
        snapshot = copy.deepcopy(kv.values)
        for _attempt in range(3):
            identity = store(kv)
            resumed = await identity.calibrate(
                TARGET, never_fetch, decision="new", confirmation=token
            )
            assert resumed.generation == verified.generation
            assert resumed.calibration_id != verified.calibration_id
            identity.assert_current(resumed)
        assert kv.values == snapshot
        assert kv.writes == 2
        current = await identity.calibrate(TARGET, never_fetch)
        assert current == resumed

    asyncio.run(run())


@pytest.mark.parametrize("decision", ["continue", "new"])
def test_acked_empty_source_requires_fresh_confirmation_on_cold_start(decision):
    async def run():
        kv = MemoryKV()
        identity, verified, old_token = await admitted(kv)
        await identity.record_inventory_acked(verified)
        identity = store(kv)
        pending = await challenge(identity, decision="new", confirmation=old_token)
        assert pending.challenge_token != old_token
        assert pending.allowed_decisions == ("continue", "new")
        assert kv.values[SOURCE_IDENTITY_KEY]["receipt"] is None
        resumed = await identity.calibrate(
            TARGET,
            never_fetch,
            decision=decision,
            confirmation=pending.challenge_token,
        )
        assert (resumed.generation == verified.generation) is (decision == "continue")
        restarted = await store(kv).calibrate(
            TARGET,
            never_fetch,
            decision=decision,
            confirmation=pending.challenge_token,
        )
        assert restarted.generation == resumed.generation

    asyncio.run(run())


@pytest.mark.parametrize("target", [TARGET, OTHER_TARGET])
def test_cold_start_checks_every_anchor_and_one_match_is_enough_without_conflict(
    target,
):
    async def run():
        kv = MemoryKV()
        original, verified, token = await anchored(kv)
        original_id = original.session_id(verified, "ses_native")
        calls = []

        async def fetch(native_id):
            calls.append(native_id)
            if native_id == "ses_first":
                return {"id": native_id, "time": {"created": 1000}}
            return None

        identity = store(kv)
        resumed = await identity.calibrate(
            target, fetch, decision="new", confirmation=token
        )
        assert calls == ["ses_first", "ses_second"]
        assert resumed.generation == verified.generation
        assert identity.session_id(resumed, "ses_native") == original_id
        assert kv.values[SOURCE_IDENTITY_KEY]["target"] == target.wire()
        if target != TARGET:
            assert kv.values[SOURCE_IDENTITY_KEY]["receipt"] is None

    asyncio.run(run())


@pytest.mark.parametrize("conflict", ["created", "id", "missing"])
def test_explicit_conflict_overrides_a_matching_anchor_and_all_missing_need_confirmation(
    conflict,
):
    async def run():
        kv = MemoryKV()
        _original, verified, _token = await anchored(kv)
        calls = []

        async def fetch(native_id):
            calls.append(native_id)
            if conflict == "missing":
                return None
            if native_id == "ses_first":
                return {"id": native_id, "time": {"created": 1000}}
            return {
                "id": "ses_other" if conflict == "id" else native_id,
                "time": {"created": 9999 if conflict == "created" else 1001},
            }

        identity = store(kv)
        with pytest.raises(SourceIdentityError) as caught:
            await identity.calibrate(OTHER_TARGET, fetch)
        assert calls == ["ses_first", "ses_second"]
        assert caught.value.allowed_decisions == ("continue", "new")
        with pytest.raises(SourceIdentityError):
            identity.assert_current(verified)
        resumed = await identity.calibrate(
            OTHER_TARGET,
            never_fetch,
            decision="continue",
            confirmation=caught.value.challenge_token,
        )
        assert resumed.generation == verified.generation
        assert kv.values[SOURCE_IDENTITY_KEY]["anchors"] == []
        await identity.record_anchor_after_ack(resumed, "ses_second", 9999)

    asyncio.run(run())


@pytest.mark.parametrize(
    "observed",
    [
        "error",
        {},
        [],
        {"id": "ses_first", "time": {}},
        {"id": "ses_first", "time": {"created": True}},
        {"id": "ses_first", "time": {"created": "1000"}},
        {"id": "ses_first", "time": {"created": -1}},
        {"id": "ses_first", "time": {"created": 10**20}},
    ],
)
def test_authentication_network_and_invalid_responses_never_become_missing(observed):
    async def run():
        kv = MemoryKV()
        _identity, _verified, _token = await anchored(kv)
        snapshot = copy.deepcopy(kv.values)
        identity = store(kv)
        calls = []

        async def fetch(native_id):
            calls.append(native_id)
            if native_id == "ses_second":
                return {"id": native_id, "time": {"created": 1001}}
            if observed == "error":
                raise OSError("synthetic-secret credential and raw body")
            return observed

        with pytest.raises(SourceProbeError) as caught:
            await identity.calibrate(OTHER_TARGET, fetch)
        assert calls == ["ses_first", "ses_second"]
        assert_sanitized(caught.value)
        assert caught.value.challenge_token is None
        assert kv.values == snapshot

    asyncio.run(run())


def test_logical_source_change_requires_new_even_if_old_anchors_exist():
    async def run():
        kv = MemoryKV()
        _original, verified, old_token = await anchored(kv)
        target = SourceTarget("manual:another-source", TARGET.connection_generation)
        identity = store(kv)
        pending = await challenge(identity, target)
        assert pending.allowed_decisions == ("new",)
        rejected = await challenge(
            identity,
            target,
            decision="continue",
            confirmation=pending.challenge_token,
        )
        assert rejected.challenge_token == pending.challenge_token
        restarted = await store(kv).calibrate(
            target,
            never_fetch,
            decision="new",
            confirmation=pending.challenge_token,
        )
        assert restarted.generation != verified.generation
        assert pending.challenge_token != old_token

    asyncio.run(run())


def test_old_receipt_cannot_authorize_later_target_change_or_revisit():
    async def run():
        kv = MemoryKV()
        identity, first, old_token = await admitted(kv)
        pending = await challenge(
            identity, OTHER_TARGET, decision="new", confirmation=old_token
        )
        assert pending.challenge_token != old_token
        assert kv.values[SOURCE_IDENTITY_KEY]["receipt"] is None
        second = await identity.calibrate(
            OTHER_TARGET,
            never_fetch,
            decision="new",
            confirmation=pending.challenge_token,
        )
        assert second.generation != first.generation
        revisited = await challenge(
            identity, TARGET, decision="new", confirmation=old_token
        )
        assert revisited.challenge_token not in {old_token, pending.challenge_token}
        assert kv.values[SOURCE_IDENTITY_KEY]["generation"] == second.generation

    asyncio.run(run())


def test_missing_identity_cannot_reuse_the_old_configuration_confirmation():
    async def run():
        kv = MemoryKV()
        _identity, original, token = await admitted(kv)
        del kv.values[SOURCE_IDENTITY_KEY]
        identity = store(kv)
        pending = await challenge(identity, decision="new", confirmation=token)
        assert pending.allowed_decisions == ("new",)
        assert pending.challenge_token != token
        fresh = await identity.calibrate(
            TARGET,
            never_fetch,
            decision="new",
            confirmation=pending.challenge_token,
        )
        assert fresh.generation != original.generation

    asyncio.run(run())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", 99),
        ("version", True),
        ("owner", "other-owner"),
        ("generation", "startup-id"),
        ("logicalSource", ""),
        ("target", None),
        ("inventoryAcked", 1),
        ("anchors", [{"id": "ses_one", "created": "123"}]),
        ("anchors", [{"id": "ses_one", "created": 123}] * 2),
        ("anchors", [{"id": "ses_one", "created": 123}] * 9),
        ("challenge", {}),
        ("receipt", {}),
    ],
)
def test_invalid_owned_fields_quarantine_as_new_without_overwriting_other_keys(
    field, value
):
    async def run():
        kv = MemoryKV()
        _identity, _verified, token = await admitted(kv)
        kv.values[SOURCE_IDENTITY_KEY][field] = value
        identity = store(kv)
        pending = await challenge(identity, decision="new", confirmation=token)
        assert pending.allowed_decisions == ("new",)
        assert pending.challenge_token != token
        assert kv.values["unrelated"] == {"must": "survive"}
        assert kv.values[SOURCE_IDENTITY_KEY]["generation"] is None

    asyncio.run(run())


@pytest.mark.parametrize("value", [None, {}, [], "not-a-document"])
def test_absent_empty_and_wrong_shape_source_documents_require_new(value):
    async def run():
        kv = MemoryKV()
        kv.values[SOURCE_IDENTITY_KEY] = value
        pending = await challenge(store(kv))
        assert pending.allowed_decisions == ("new",)
        assert kv.values["unrelated"] == {"must": "survive"}

    asyncio.run(run())


def test_owner_mismatch_cannot_consume_another_owners_challenge():
    async def run():
        kv = MemoryKV()
        old_pending = await challenge(store(kv))
        changed = store(kv, owner="connector-id/different-runtime")
        pending = await challenge(
            changed,
            decision="new",
            confirmation=old_pending.challenge_token,
        )
        assert pending.challenge_token != old_pending.challenge_token
        assert pending.allowed_decisions == ("new",)

    asyncio.run(run())


def test_whole_kv_corruption_is_a_storage_error_and_is_never_replaced(tmp_path):
    kv = JsonKeyValueStore(tmp_path / "identity.json")
    malformed = "{synthetic-secret invalid JSON"
    kv.path.write_text(malformed, encoding="utf-8")
    with pytest.raises(SourceStorageError) as caught:
        store(kv)
    assert_sanitized(caught.value)
    assert kv.path.read_text(encoding="utf-8") == malformed


def test_real_atomic_json_storage_preserves_other_runtime_state(tmp_path):
    async def run():
        kv = JsonKeyValueStore(tmp_path / "identity.json")
        kv.set("existing-outbox", {"notices": ["keep-me"]})
        identity, verified, _token = await admitted(kv)
        await identity.record_anchor_after_ack(verified, "ses_native", 123)
        await identity.record_inventory_acked(verified)
        assert kv.get("existing-outbox") == {"notices": ["keep-me"]}
        content = json.loads(kv.path.read_text(encoding="utf-8"))
        assert (
            content["values"][SOURCE_IDENTITY_KEY]["generation"] == verified.generation
        )

    asyncio.run(run())


def test_get_failure_is_sanitized_and_does_not_write():
    kv = MemoryKV()
    kv.get_error = True
    with pytest.raises(SourceStorageError) as caught:
        store(kv)
    assert_sanitized(caught.value)
    assert kv.writes == 0


def test_persisted_confirmation_survives_a_lost_local_write_receipt():
    class CommitThenFailKV(MemoryKV):
        lose_receipt = False

        def set(self, key, value):
            super().set(key, value)
            if self.lose_receipt:
                raise OSError("synthetic-secret write receipt lost after commit")

    async def run():
        kv = CommitThenFailKV()
        identity = store(kv)
        pending = await challenge(identity)
        kv.lose_receipt = True
        with pytest.raises(SourceStorageError) as caught:
            await identity.calibrate(
                TARGET,
                never_fetch,
                decision="new",
                confirmation=pending.challenge_token,
            )
        assert_sanitized(caught.value)
        committed = kv.values[SOURCE_IDENTITY_KEY]["generation"]
        assert committed is not None
        kv.lose_receipt = False
        restarted = await store(kv).calibrate(
            TARGET,
            never_fetch,
            decision="new",
            confirmation=pending.challenge_token,
        )
        assert restarted.generation == committed
        assert kv.writes == 2

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["challenge", "consume", "inventory", "anchor"])
def test_any_write_failure_fences_all_future_operations_without_advancing_state(
    operation,
):
    async def run():
        kv = MemoryKV()
        verified = None
        if operation == "challenge":
            identity = store(kv)
        elif operation == "consume":
            identity = store(kv)
            pending = await challenge(identity)
        else:
            identity, verified, _token = await admitted(kv)
        snapshot = copy.deepcopy(kv.values)
        kv.set_error = True
        with pytest.raises(SourceStorageError) as caught:
            if operation == "challenge":
                await identity.calibrate(TARGET, never_fetch)
            elif operation == "consume":
                await identity.calibrate(
                    TARGET,
                    never_fetch,
                    decision="new",
                    confirmation=pending.challenge_token,
                )
            elif operation == "inventory":
                await identity.record_inventory_acked(verified)
            else:
                await identity.record_anchor_after_ack(verified, "ses_native", 123)
        assert_sanitized(caught.value)
        assert kv.values == snapshot
        kv.set_error = False
        with pytest.raises(SourceStorageError):
            await identity.calibrate(TARGET, never_fetch)
        if verified is not None:
            with pytest.raises(SourceStorageError):
                identity.assert_current(verified)
            with pytest.raises(SourceStorageError):
                await identity.record_anchor_after_ack(verified, "ses_native", 123)

    asyncio.run(run())


def test_generation_and_ack_fence_immediately_when_target_changes():
    async def run():
        kv = MemoryKV()
        identity, old, _token = await anchored(kv)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def fetch(native_id):
            entered.set()
            await release.wait()
            return {
                "id": native_id,
                "time": {"created": 1000 if native_id == "ses_first" else 1001},
            }

        task = asyncio.create_task(identity.calibrate(OTHER_TARGET, fetch))
        await entered.wait()
        with pytest.raises(SourceIdentityError):
            identity.assert_current(old)
        release.set()
        current = await task
        assert current.generation == old.generation
        assert current.calibration_id != old.calibration_id
        with pytest.raises(SourceIdentityError):
            await identity.record_inventory_acked(old)
        with pytest.raises(SourceIdentityError):
            identity.session_id(old, "ses_native")
        await identity.record_inventory_acked(current)

    asyncio.run(run())


def test_fencing_during_probe_prevents_late_verification_and_persistence():
    async def run():
        kv = MemoryKV()
        identity, _verified, _token = await anchored(kv)
        snapshot = copy.deepcopy(kv.values)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def fetch(native_id):
            entered.set()
            await release.wait()
            return {
                "id": native_id,
                "time": {"created": 1000 if native_id == "ses_first" else 1001},
            }

        task = asyncio.create_task(identity.calibrate(OTHER_TARGET, fetch))
        await entered.wait()
        identity.fence()
        release.set()
        with pytest.raises(SourceIdentityError):
            await task
        assert kv.values == snapshot

    asyncio.run(run())


def test_cancelled_probe_keeps_source_quarantined_without_committing():
    async def run():
        kv = MemoryKV()
        identity, old, _token = await anchored(kv)
        snapshot = copy.deepcopy(kv.values)
        entered = asyncio.Event()

        async def fetch(native_id):
            entered.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(identity.calibrate(OTHER_TARGET, fetch))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(SourceIdentityError):
            identity.assert_current(old)
        assert kv.values == snapshot

    asyncio.run(run())


def test_concurrent_same_confirmation_consumes_once_and_yields_one_current_identity():
    async def run():
        kv = MemoryKV()
        identity = store(kv)
        pending = await challenge(identity)
        first, second = await asyncio.gather(
            *(
                identity.calibrate(
                    TARGET,
                    never_fetch,
                    decision="new",
                    confirmation=pending.challenge_token,
                )
                for _attempt in range(2)
            )
        )
        assert first == second
        assert kv.writes == 2

    asyncio.run(run())


def test_anchor_storage_is_bounded_and_same_native_identity_cannot_change_creation():
    async def run():
        kv = MemoryKV()
        identity, verified, _token = await admitted(kv)
        for index in range(20):
            await identity.record_anchor_after_ack(
                verified, f"ses_{index}", 1000 + index
            )
        saved = kv.values[SOURCE_IDENTITY_KEY]
        assert len(saved["anchors"]) == MAX_SOURCE_ANCHORS
        assert saved["anchors"][0] == {"id": "ses_12", "created": 1012}
        assert saved["receipt"]["generation"] == verified.generation
        assert saved["challenge"] is None
        snapshot = copy.deepcopy(kv.values)
        with pytest.raises(SourceIdentityError):
            await identity.record_anchor_after_ack(verified, "ses_19", 9999)
        with pytest.raises(SourceIdentityError):
            identity.assert_current(verified)
        assert kv.values == snapshot

    asyncio.run(run())


def test_source_namespace_stays_stable_across_connection_restarts_and_changes_on_new_source():
    async def run():
        kv = MemoryKV()
        identity, first, _token = await admitted(kv)
        native_id = "ses_中文"
        original = identity.session_id(first, native_id)
        assert original != identity.session_id(first, "ses_other")
        pending = await challenge(identity, OTHER_TARGET)
        second = await identity.calibrate(
            OTHER_TARGET,
            never_fetch,
            decision="new",
            confirmation=pending.challenge_token,
        )
        assert identity.session_id(second, native_id) != original
        assert len(original) == len("opencode-") + 64
        assert native_id not in original

    asyncio.run(run())


@pytest.mark.parametrize(
    "generation",
    [
        (None, 0, "http://localhost:80/", None),
        (None, 123, "https://[::1]:443", "2.2.5"),
    ],
)
def test_target_preserves_optional_native_facts_and_normalizes_loopback(generation):
    target = SourceTarget("manual:source", generation)
    assert target.connection_generation[0] is None
    assert target.connection_generation[1] == generation[1]
    assert target.connection_generation[3] == generation[3]
    assert target.connection_generation[2] in {
        "http://127.0.0.1",
        "https://[::1]",
    }


@pytest.mark.parametrize(
    "logical,generation",
    [
        ("", TARGET.connection_generation),
        ("bad\ud800", TARGET.connection_generation),
        ("source", ("id", -1, "http://127.0.0.1", "2.2.5")),
        ("source", ("id", True, "http://127.0.0.1", "2.2.5")),
        ("source", ("id", 1, "http://synthetic-secret@127.0.0.1", "2.2.5")),
        ("source", ("id", 1, "https://example.com", "2.2.5")),
        ("source", ("id", 1, "http://127.0.0.1", [])),
        ("source", ("id", 1, "http://127.0.0.1")),
    ],
)
def test_target_rejects_unsafe_invalid_facts_without_echo_or_exception_chain(
    logical, generation
):
    with pytest.raises(SourceIdentityError) as caught:
        SourceTarget(logical, generation)
    assert_sanitized(caught.value)


@pytest.mark.parametrize("field", ["decision", "target"])
def test_unhashable_malformed_receipt_fields_quarantine_instead_of_crashing(field):
    async def run():
        kv = MemoryKV()
        _identity, _verified, _token = await admitted(kv)
        kv.values[SOURCE_IDENTITY_KEY]["receipt"][field] = []
        pending = await challenge(store(kv))
        assert pending.allowed_decisions == ("new",)

    asyncio.run(run())
