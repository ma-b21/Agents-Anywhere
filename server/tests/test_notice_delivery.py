from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from pydantic import ValidationError

from agent_server.core.notice_delivery import (
    NoticeDeliveryItem,
    NoticeDeliveryRequest,
    delivery_digest,
)
from agent_server.infra.redis_coordinator import RedisCoordinator
from agent_server.infra.timeline_broker import TimelineBroker
from agent_server.services.connector_notifications import (
    InteractionNotificationHandler,
    NotificationValidationError,
)
from agent_server.services.notice_delivery import NoticeDeliveryService


class Store:
    def __init__(self):
        self.session = SimpleNamespace(
            connectorId="c", runtime="opencode", runtimeId="rti_o"
        )
        self.unconfigured = set()
        self.fences = []

    async def get_session(self, session_id):
        if session_id != "s":
            raise KeyError(session_id)
        return self.session

    async def get_session_seq(self, session_id):
        return 7

    async def get_unconfigured_runtime_ids(self, connector_id):
        return self.unconfigured

    @asynccontextmanager
    async def session_revision_fence(self, session_id):
        self.fences.append(session_id)
        yield


def item(
    operation="admit",
    *,
    lease=None,
    revision=1,
    status="open",
    notice_id="n",
    **changes,
):
    value = {
        "deliveryId": f"d-{operation}-{revision}",
        "operation": operation,
        "runtime": "opencode",
        "runtimeId": "rti_o",
        "sessionId": "s",
        "sourceNamespace": "source",
    }
    if lease is not None:
        value["leaseId"] = lease
    if operation == "upsert":
        value["notice"] = {
            "noticeId": notice_id,
            "sessionId": "s",
            "source": {"runtime": "opencode"},
            "type": "interaction",
            "title": "Choose 中文",
            "status": status,
            "revision": revision,
            "actions": [],
            "responseRequired": False,
        }
    value.update(changes)
    return value


def services(distributed, **kwargs):
    redis = FakeServer()
    values = []
    for _ in range(2 if distributed else 1):
        coordinator = (
            RedisCoordinator(client=FakeRedis(server=redis, decode_responses=True))
            if distributed
            else RedisCoordinator()
        )
        epoch = ["epoch-1"]

        async def server_epoch(*, client=None, epoch=epoch):
            return epoch[0]

        coordinator.server_epoch = server_epoch
        broker = TimelineBroker(coordinator)
        service = NoticeDeliveryService(coordinator, broker, **kwargs)
        service.test_epoch = epoch
        values.append(service)
    if not distributed:
        values.append(values[0])
    return values


async def send(service, store, value, *, connector="c"):
    payload = NoticeDeliveryRequest(deliveryVersion=1, items=[value])
    return (await service.deliver(store, connector, payload)).results[0]


@pytest.mark.parametrize("distributed", [False, True])
def test_ordered_settled_duplicate_conflict_and_late_open(distributed):
    async def exercise():
        left, right = services(distributed)
        store = Store()
        admitted = await send(left, store, item())
        lease = admitted.leaseId
        assert admitted.outcome == "admitted"
        assert (await send(right, store, item())).leaseId == lease
        opened = item("upsert", lease=lease)
        assert (await send(left, store, opened)).outcome == "published"
        assert (await send(right, store, opened)).outcome == "duplicate"
        conflict = copy.deepcopy(opened)
        conflict["notice"]["title"] = "different"
        assert (await send(right, store, conflict)).code == "version_conflict"
        assert (
            await send(
                right, store, item("upsert", lease=lease, revision=2, status="resolved")
            )
        ).outcome == "published"
        assert (await send(left, store, opened)).outcome == "superseded"
        assert (
            await send(left, store, item("upsert", lease=lease, revision=3))
        ).outcome == "superseded"
        key = left._key("c", NoticeDeliveryItem.model_validate(opened))
        guard = await left._load(key)
        assert guard["notices"]["n"]["revision"] == 2
        assert guard["notices"]["n"]["settled"] is True

    asyncio.run(exercise())


@pytest.mark.parametrize("distributed", [False, True])
def test_missing_expired_and_reset_lease_never_recreate_from_data(distributed):
    async def exercise():
        service, _ = services(distributed)
        store = Store()
        assert (
            await send(service, store, item("upsert", lease="a" * 64))
        ).code == "reconcile_required"
        first = (await send(service, store, item())).leaseId
        old = item("upsert", lease=first)
        key = service._key("c", NoticeDeliveryItem.model_validate(old))
        if distributed:
            await service._coordinator.client.delete(key)
        else:
            service._local[key] = (0, service._local[key][1])
        assert (await send(service, store, old)).code == "reconcile_required"
        assert await service._load(key) is None
        second = (await send(service, store, item())).leaseId
        assert first != second
        assert (await send(service, store, old)).code == "reconcile_required"
        third = (await send(service, store, item("reset", lease=second))).leaseId
        assert third not in {first, second}
        assert (
            await send(service, store, item("reset", lease=second))
        ).code == "reconcile_required"
        assert (
            await send(service, store, item("upsert", lease=third))
        ).outcome == "published"

    asyncio.run(exercise())


@pytest.mark.parametrize("distributed", [False, True])
def test_binding_rejection_before_any_fence_or_lease_and_no_source_parallelism(
    distributed,
):
    async def exercise():
        service, _ = services(distributed)
        store = Store()
        for value, connector, code in [
            (item(), "other", "session_binding_mismatch"),
            (item(sessionId="missing"), "c", "session_not_found"),
            (item(runtimeId="rti_other"), "c", "session_binding_mismatch"),
        ]:
            assert (await send(service, store, value, connector=connector)).code == code
            assert store.fences == []
        store.unconfigured = {"rti_o"}
        assert (await send(service, store, item())).code == "runtime_not_configured"
        assert store.fences == []
        store.unconfigured = set()
        lease = (await send(service, store, item())).leaseId
        assert (
            await send(service, store, item(sourceNamespace="different"))
        ).code == "source_conflict"
        assert (
            await send(
                service, store, item("upsert", lease=lease, sourceNamespace="different")
            )
        ).code == "source_conflict"

    asyncio.run(exercise())


@pytest.mark.parametrize("distributed", [False, True])
def test_capacity_invalidates_entire_lease_without_forgetting_one_tombstone(
    distributed,
):
    async def exercise():
        service, _ = services(distributed, max_notices=1)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        assert (
            await send(service, store, item("upsert", lease=lease, status="resolved"))
        ).outcome == "published"
        assert (
            await send(service, store, item("upsert", lease=lease, notice_id="other"))
        ).code == "capacity_exceeded"
        assert (
            await send(service, store, item("upsert", lease=lease, revision=2))
        ).code == "reconcile_required"
        assert (await send(service, store, item())).leaseId != lease

    asyncio.run(exercise())


def test_local_scope_budget_and_pending_publish_failure_retry(monkeypatch):
    async def exercise():
        service, _ = services(False, max_scopes=1)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        service._local["another"] = service._local.pop(next(iter(service._local)))
        assert (await send(service, store, item())).code == "capacity_exceeded"
        service._local.clear()
        lease = (await send(service, store, item())).leaseId
        calls = []

        async def fail(session_id, envelope):
            calls.append(envelope)
            raise OSError("publish failed")

        monkeypatch.setattr(service._broker, "publish", fail)
        settled = item("upsert", lease=lease, revision=2, status="resolved")
        with pytest.raises(OSError):
            await send(service, store, settled)
        assert (
            await send(service, store, item("upsert", lease=lease))
        ).outcome == "superseded"

        async def succeed(session_id, envelope):
            calls.append(envelope)

        monkeypatch.setattr(service._broker, "publish", succeed)
        assert (await send(service, store, settled)).outcome == "duplicate"
        assert len(calls) == 2
        stamp = calls[-1]["notices"][0]["metadata"]["noticeDelivery"]
        assert stamp == {
            "version": 1,
            "sourceNamespace": "source",
            "leaseId": lease,
            "revision": 2,
            "settled": True,
        }

    asyncio.run(exercise())


def test_redis_recovered_old_document_with_new_epoch_is_not_accepted():
    async def exercise():
        service, _ = services(True)
        store = Store()
        old = (await send(service, store, item())).leaseId
        service.test_epoch[0] = "epoch-2"
        assert (
            await send(service, store, item("upsert", lease=old))
        ).code == "reconcile_required"
        assert (
            await send(service, store, item("reset", lease=old))
        ).code == "reconcile_required"
        new = (await send(service, store, item())).leaseId
        assert old != new
        assert (
            await send(service, store, item("upsert", lease=new))
        ).outcome == "published"

    asyncio.run(exercise())


@pytest.mark.parametrize("distributed", [False, True])
def test_expiry_between_validation_and_commit_cannot_resurrect_guard(
    distributed, monkeypatch
):
    async def exercise():
        service, _ = services(distributed)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        original = service._commit

        async def expire(key, old, new, *args, **kwargs):
            if distributed:
                await service._coordinator.client.delete(key)
            else:
                service._local[key] = (0, service._local[key][1])
            await original(key, old, new, *args, **kwargs)

        monkeypatch.setattr(service, "_commit", expire)
        assert (
            await send(service, store, item("upsert", lease=lease))
        ).code == "reconcile_required"
        assert (
            await service._load(
                service._key("c", NoticeDeliveryItem.model_validate(item()))
            )
            is None
        )

    asyncio.run(exercise())


def test_redis_atomic_publication_and_cross_worker_concurrent_terminal():
    async def exercise():
        left, right = services(True)
        store = Store()
        lease = (await send(left, store, item())).leaseId
        pubsub = left._coordinator.client.pubsub()
        await pubsub.subscribe(left._coordinator.channel("timeline", "s"))
        await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)
        results = await asyncio.gather(
            send(
                left, store, item("upsert", lease=lease, revision=2, status="resolved")
            ),
            send(right, store, item("upsert", lease=lease)),
        )
        assert results[0].outcome == "published"
        guard = await right._load(
            right._key("c", NoticeDeliveryItem.model_validate(item()))
        )
        assert guard["notices"]["n"]["settled"] is True
        event = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)
        assert event is not None
        assert json.loads(event["data"])["notices"][0]["status"] == "resolved"
        await pubsub.aclose()

    asyncio.run(exercise())


@pytest.mark.parametrize("revision", [0, -1, True, 1.5, "1", 2**53])
def test_invalid_notice_revisions_are_per_item_rejected(revision):
    async def exercise():
        service, _ = services(False)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        assert (
            await send(service, store, item("upsert", lease=lease, revision=revision))
        ).code == "invalid_notice"

    asyncio.run(exercise())


def test_partial_receipts_bound_to_original_index_id_and_digest():
    async def exercise():
        service, _ = services(False)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        values = [
            item("upsert", lease=lease),
            item("upsert", lease="a" * 64, revision=2),
        ]
        response = await service.deliver(
            store, "c", NoticeDeliveryRequest(deliveryVersion=1, items=values)
        )
        assert [result.outcome for result in response.results] == [
            "published",
            "rejected",
        ]
        for index, result in enumerate(response.results):
            assert (result.index, result.deliveryId, result.requestDigest) == (
                index,
                values[index]["deliveryId"],
                delivery_digest(values[index]),
            )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "change",
    [
        {"leaseId": None},
        {"notice": None},
        {"extra": 1},
        {"runtime": "codex"},
        {"deliveryId": "not safe"},
        {"operation": "future"},
    ],
)
def test_request_shape_is_not_legacy_tolerant(change):
    with pytest.raises(ValidationError):
        NoticeDeliveryRequest(deliveryVersion=1, items=[item(**change)])


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_strict_delivery_version(version):
    with pytest.raises(ValidationError):
        NoticeDeliveryRequest(deliveryVersion=version, items=[item()])


def test_legacy_opencode_notices_cannot_bypass_ordering_but_codex_unchanged():
    async def exercise():
        store = Store()
        handler = InteractionNotificationHandler(store)
        notice = item("upsert", lease="a" * 64)["notice"]
        notice.update(runtime="opencode", runtimeId="rti_o")
        with pytest.raises(NotificationValidationError, match="notice-delivery"):
            await handler.apply(connector_id="c", method="notice.upsert", params=notice)
        store.session.runtime = "codex"
        notice["runtime"] = "codex"
        notice["source"]["runtime"] = "codex"
        result = await handler.apply(
            connector_id="c", method="notice.upsert", params=notice
        )
        assert result.notices[0].source.runtime == "codex"

    asyncio.run(exercise())


def test_generated_wire_contract_and_shared_example():
    from scripts.export_notice_delivery_schemas import ROOT, artifacts

    for name, content in artifacts().items():
        assert (ROOT / name).read_bytes() == content
    example = json.loads((ROOT / "example.json").read_text(encoding="utf-8"))
    parsed = NoticeDeliveryRequest.model_validate(example["request"])
    assert (
        delivery_digest(parsed.items[0].wire())
        == example["response"]["results"][0]["requestDigest"]
    )


def test_real_http_authentication_session_fence_and_strict_response(tmp_path):
    from test_backend_mvp import create_connector_and_session, make_client

    with make_client(tmp_path) as client:
        client.headers["X-AA-Client-Features"] = "opencode-ui-v1"
        connector, token, session_id, _ = create_connector_and_session(
            client, runtime="opencode"
        )
        value = item(runtimeId="opencode", sessionId=session_id)
        body = {"deliveryVersion": 1, "items": [value]}
        route = "/connector/notice-delivery"
        assert client.post(route, json=body).status_code == 422
        assert (
            client.post(
                route, json=body, headers={"Authorization": "Bearer invalid"}
            ).status_code
            == 401
        )
        auth = {"Authorization": f"Bearer {token}"}
        response = client.post(route, json=body, headers=auth)
        assert response.status_code == 200, response.text
        result = response.json()["results"][0]
        assert result["outcome"] == "admitted"
        assert "code" not in result
        assert result["requestDigest"] == delivery_digest(value)
        value = item(
            "upsert",
            lease=result["leaseId"],
            runtimeId="opencode",
            sessionId=session_id,
        )
        value["notice"]["sessionId"] = session_id
        response = client.post(
            route, json={"deliveryVersion": 1, "items": [value]}, headers=auth
        )
        assert response.status_code == 200, response.text
        assert response.json()["results"][0]["outcome"] == "published"
        # This is a RuntimeLive fact, not a durable notice record.
        assert client.app.state.notice_delivery._local
        assert connector


@pytest.mark.parametrize(
    "status", ["resolved", "closed", "expired", "cancelled", "failed"]
)
def test_terminal_notice_cannot_keep_interactive_controls(status):
    async def exercise():
        service, _ = services(False)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        for field, value in [
            ("responseRequired", True),
            ("actions", [{"actionId": "submit", "label": "Go"}]),
            ("blocking", {"scope": "session", "targetId": "s"}),
        ]:
            packet = item("upsert", lease=lease, status=status)
            packet["notice"][field] = value
            assert (await send(service, store, packet)).code == "invalid_settled_notice"

    asyncio.run(exercise())


def test_redis_failure_never_falls_back_to_local_and_lock_loss_has_no_publication(
    monkeypatch,
):
    async def exercise():
        service, _ = services(True)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        original = service._commit

        async def lose_lock(key, old, new, lock_name, *args, **kwargs):
            lock_key, _ = service._coordinator.lock_fence(lock_name)
            await service._coordinator.client.delete(lock_key)
            await original(key, old, new, lock_name, *args, **kwargs)

        monkeypatch.setattr(service, "_commit", lose_lock)
        with pytest.raises(RuntimeError, match="lock lost|no longer owned"):
            await send(service, store, item("upsert", lease=lease))
        key = service._key("c", NoticeDeliveryItem.model_validate(item()))
        assert (await service._load(key))["notices"] == {}
        assert service._local == {}

    asyncio.run(exercise())


def test_expiry_after_watch_before_exec_rejects_without_publishing(monkeypatch):
    async def exercise():
        service, _ = services(True)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        key = service._key("c", NoticeDeliveryItem.model_validate(item()))
        client = service._coordinator.client
        factory = client.pipeline

        def pipeline(*args, **kwargs):
            pipe = factory(*args, **kwargs)
            execute = pipe.execute

            async def expire_then_execute(*args, **kwargs):
                await client.delete(key)
                return await execute(*args, **kwargs)

            pipe.execute = expire_then_execute
            return pipe

        monkeypatch.setattr(client, "pipeline", pipeline)
        assert (
            await send(service, store, item("upsert", lease=lease))
        ).code == "reconcile_required"
        assert await service._load(key) is None

    asyncio.run(exercise())


def test_epoch_change_before_watch_cannot_publish_restored_old_doc(monkeypatch):
    async def exercise():
        service, _ = services(True)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        original = service._commit

        async def restart(key, old, new, *args, **kwargs):
            # Preserve old document/token, as an AOF restore would, but change
            # epoch after _apply's preliminary epoch check and before WATCH.
            service.test_epoch[0] = "new-redis-process"
            await original(key, old, new, *args, **kwargs)

        monkeypatch.setattr(service, "_commit", restart)
        assert (
            await send(service, store, item("upsert", lease=lease))
        ).code == "reconcile_required"
        key = service._key("c", NoticeDeliveryItem.model_validate(item()))
        assert (await service._load(key))["notices"] == {}

    asyncio.run(exercise())


def test_actionable_open_roundtrip_uses_real_notice_action_shape():
    async def exercise():
        service, _ = services(False)
        store = Store()
        queue = await service._broker.register("s")
        lease = (await send(service, store, item())).leaseId
        value = item("upsert", lease=lease)
        value["notice"].update(
            interactionType="approval",
            responseRequired=True,
            blocking={"scope": "session", "targetId": "s"},
            actions=[{"actionId": "allow", "label": "Allow", "style": "primary"}],
        )
        assert (await send(service, store, value)).outcome == "published"
        envelope = json.loads(await queue.get())
        assert envelope["notices"][0]["actions"][0]["actionId"] == "allow"
        assert envelope["notices"][0]["responseRequired"] is True

    asyncio.run(exercise())


def test_final_epoch_reads_actual_watched_pipeline_connection(monkeypatch):
    async def exercise():
        service, _ = services(True)
        coordinator = service._coordinator
        coordinator.server_epoch = RedisCoordinator.server_epoch.__get__(coordinator)
        store = Store()
        watched_epoch = ["epoch-1"]
        watched_reads = []

        async def info(**kwargs):
            return {"run_id": "epoch-1"}

        monkeypatch.setattr(coordinator.client, "info", info)
        factory = coordinator.client.pipeline

        def pipeline(*args, **kwargs):
            pipe = factory(*args, **kwargs)

            async def pinned_info(**kwargs):
                assert pipe.watching
                watched_reads.append(True)
                return {"run_id": watched_epoch[0]}

            pipe.info = pinned_info
            return pipe

        monkeypatch.setattr(coordinator.client, "pipeline", pipeline)
        lease = (await send(service, store, item())).leaseId
        watched_epoch[0] = "epoch-2"
        assert (
            await send(service, store, item("upsert", lease=lease))
        ).code == "reconcile_required"
        assert len(watched_reads) == 2

    asyncio.run(exercise())


def test_request_budgets_are_utf8_bytes_and_bounded_batch_size():
    values = [item(deliveryId=f"d-{index}") for index in range(65)]
    with pytest.raises(ValidationError):
        NoticeDeliveryRequest(deliveryVersion=1, items=values)
    with pytest.raises(ValidationError):
        NoticeDeliveryRequest(deliveryVersion=1, items=[item(), item()])
    large = item("upsert", lease="a" * 64)
    large["notice"]["message"] = "中" * 45000
    with pytest.raises(ValidationError):
        NoticeDeliveryRequest(deliveryVersion=1, items=[large])
    values = []
    for index in range(5):
        value = item("upsert", lease="a" * 64, deliveryId=f"d-{index}")
        value["notice"]["message"] = "x" * 110000
        values.append(value)
    with pytest.raises(ValidationError):
        NoticeDeliveryRequest(deliveryVersion=1, items=values)


def test_redis_transport_error_keeps_guard_unchanged_and_does_not_use_local(
    monkeypatch,
):
    async def exercise():
        from redis.exceptions import ConnectionError as RedisConnectionError

        service, _ = services(True)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        client = service._coordinator.client
        factory = client.pipeline

        def pipeline(*args, **kwargs):
            pipe = factory(*args, **kwargs)

            async def fail(*args, **kwargs):
                raise RedisConnectionError("isolated synthetic Redis failure")

            pipe.execute = fail
            return pipe

        monkeypatch.setattr(client, "pipeline", pipeline)
        with pytest.raises(RedisConnectionError):
            await send(service, store, item("upsert", lease=lease))
        key = service._key("c", NoticeDeliveryItem.model_validate(item()))
        assert (await service._load(key))["notices"] == {}
        assert not service._local

    asyncio.run(exercise())
