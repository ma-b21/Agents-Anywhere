from __future__ import annotations

import asyncio
import copy

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_notice_delivery import Store, item, send, services

from agent_server.api.sessions import (
    read_session_notice_result,
    read_session_notice_result_for_snapshot,
)
from agent_server.core.models import NoticeSnapshot
from agent_server.core.notice_delivery import NoticeDeliveryItem
from agent_server.core.notice_snapshot_contract import (
    snapshot_json,
    validate_notice_snapshot,
)
from agent_server.infra.connector_rpc import ConnectorOfflineError
from agent_server.infra.redis_coordinator import RedisCoordinator
from agent_server.services.notice_delivery import NoticeDeliveryError


def envelope(lease, notices=None, *, watermarks=None):
    notices = notices or []
    return {
        "version": 1,
        "scope": {
            "runtime": "opencode",
            "runtimeId": "rti_o",
            "sessionId": "s",
            "sourceNamespace": "source",
        },
        "leaseId": lease,
        "complete": True,
        "notices": notices,
        "watermarks": watermarks
        if watermarks is not None
        else [
            {"noticeId": n["noticeId"], "revision": n["revision"], "settled": False}
            for n in notices
        ],
    }


def opened(lease):
    value = item("upsert", lease=lease)
    value["notice"]["source"]["runtimeId"] = "rti_o"
    return value


@pytest.mark.parametrize("distributed", [False, True])
def test_empty_and_pending_authority_is_read_only_without_flush_or_ttl_renewal(
    distributed,
):
    async def exercise():
        service, _ = services(distributed)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        key = service._key("c", NoticeDeliveryItem.model_validate(item()))
        before = (
            copy.deepcopy(service._local)
            if not distributed
            else await service._coordinator.client.get(key)
        )
        fences = list(store.fences)
        await service.validate_snapshot(store, "c", envelope(lease))
        after = (
            copy.deepcopy(service._local)
            if not distributed
            else await service._coordinator.client.get(key)
        )
        assert after == before and store.fences == fences
        value = opened(lease)
        assert (await send(service, store, value)).outcome == "published"
        snapshot = envelope(lease, [value["notice"]])
        await service.validate_snapshot(store, "c", snapshot)
        model = NoticeSnapshot.model_validate(snapshot)
        assert model.notices[0].source.runtimeId == "rti_o"
        with pytest.raises(NoticeDeliveryError):
            # Added defaults change raw digest; validate before model coercion.
            await service.validate_snapshot(store, "c", model.model_dump(mode="json"))

    asyncio.run(exercise())


@pytest.mark.parametrize("distributed", [False, True])
@pytest.mark.parametrize(
    "change", ["lease", "namespace", "binding", "unconfigured", "missing", "epoch"]
)
def test_wrong_or_missing_live_authority_is_never_admitted(distributed, change):
    async def exercise():
        service, _ = services(distributed)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        snapshot = envelope(lease)
        if change == "lease":
            snapshot["leaseId"] = "f" * 64
        elif change == "namespace":
            snapshot["scope"]["sourceNamespace"] = "different"
        elif change == "binding":
            snapshot["scope"]["runtimeId"] = "rti_other"
        elif change == "unconfigured":
            store.unconfigured = {"rti_o"}
        elif change == "epoch":
            service.test_epoch[0] = "new-process"
        else:
            key = service._key("c", NoticeDeliveryItem.model_validate(item()))
            if distributed:
                await service._coordinator.client.delete(key)
            else:
                service._local[key] = (0, service._local[key][1])
        fences = list(store.fences)
        with pytest.raises(NoticeDeliveryError):
            await service.validate_snapshot(store, "c", snapshot)
        assert store.fences == fences

    asyncio.run(exercise())


@pytest.mark.parametrize("distributed", [False, True])
def test_watermarks_no_omissions_and_settled_sticky_but_compacted_facts_need_no_guard(
    distributed,
):
    async def exercise():
        service, _ = services(distributed)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        value = opened(lease)
        snapshot = envelope(lease, [value["notice"]])
        with pytest.raises(NoticeDeliveryError, match="not_acknowledged"):
            await service.validate_snapshot(store, "c", snapshot)
        await send(service, store, value)
        with pytest.raises(NoticeDeliveryError, match="stale"):
            await service.validate_snapshot(
                store,
                "c",
                envelope(
                    lease,
                    watermarks=[{"noticeId": "n", "revision": 2, "settled": True}],
                ),
            )
        with pytest.raises(NoticeDeliveryError, match="stale"):
            await service.validate_snapshot(store, "c", envelope(lease))
        changed = copy.deepcopy(snapshot)
        changed["notices"][0]["title"] = "different"
        with pytest.raises(NoticeDeliveryError, match="not_acknowledged"):
            await service.validate_snapshot(store, "c", changed)
        settled = item("upsert", lease=lease, revision=2, status="resolved")
        settled["notice"]["source"]["runtimeId"] = "rti_o"
        await send(service, store, settled)
        with pytest.raises(NoticeDeliveryError, match="stale"):
            await service.validate_snapshot(store, "c", snapshot)
        snapshot["notices"][0]["revision"] = 3
        snapshot["watermarks"][0]["revision"] = 3
        with pytest.raises(NoticeDeliveryError, match="stale"):
            await service.validate_snapshot(store, "c", snapshot)
        facts = [{"noticeId": "n", "revision": 2, "settled": True}]
        await service.validate_snapshot(store, "c", envelope(lease, watermarks=facts))
        next_lease = (await send(service, store, item("reset", lease=lease))).leaseId
        await service.validate_snapshot(
            store, "c", envelope(next_lease, watermarks=facts)
        )
        with pytest.raises(NoticeDeliveryError):
            await service.validate_snapshot(
                store, "c", envelope(lease, watermarks=facts)
            )

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["expire", "lock", "epoch"])
def test_redis_final_read_fences_and_pinned_epoch(monkeypatch, failure):
    async def exercise():
        service, _ = services(True)
        store = Store()
        lease = (await send(service, store, item())).leaseId
        client = service._coordinator.client
        key = service._key("c", NoticeDeliveryItem.model_validate(item()))
        factory = client.pipeline
        reads = []
        service._coordinator.server_epoch = RedisCoordinator.server_epoch.__get__(
            service._coordinator
        )

        def pipeline(*args, **kwargs):
            pipe = factory(*args, **kwargs)
            execute = pipe.execute

            async def info(**kwargs):
                assert pipe.watching
                reads.append(True)
                return {"run_id": "changed" if failure == "epoch" else "epoch-1"}

            async def invalidate():
                if failure == "expire":
                    await client.delete(key)
                elif failure == "lock":
                    lock_key, _ = service._coordinator.lock_fence("session-revision:s")
                    await client.delete(lock_key)
                return await execute()

            pipe.info = info
            pipe.execute = invalidate
            return pipe

        monkeypatch.setattr(client, "pipeline", pipeline)
        with pytest.raises((NoticeDeliveryError, RuntimeError)):
            await service.validate_snapshot(store, "c", envelope(lease))
        assert reads == [True]
        assert service._local == {}

    asyncio.run(exercise())


def test_bad_models_and_full_default_watermark_capacity():
    value = envelope("a" * 64)
    value["watermarks"] = [
        {"noticeId": str(i), "revision": 1, "settled": True} for i in range(4608)
    ]
    assert len(NoticeSnapshot.model_validate(value).watermarks) == 4608
    value["version"] = True
    with pytest.raises(ValidationError):
        NoticeSnapshot.model_validate(value)


def test_rpc_envelope_preserved_only_after_guard_validation_and_failure_is_null():
    from types import SimpleNamespace

    async def exercise():
        service, _ = services(False)
        store = Store()
        session = SimpleNamespace(
            id="s",
            runtime="opencode",
            runtimeId="rti_o",
            connectorId="c",
            externalSessionId="native",
        )
        lease = (await send(service, store, item())).leaseId
        snapshot = envelope(lease)
        response = {"notices": [], "noticeSnapshot": snapshot}

        async def request(*args, **kwargs):
            return response

        manager = SimpleNamespace(request=request)
        result = await read_session_notice_result(
            manager, session, db=store, delivery=service
        )
        assert (
            result.noticeSnapshot is not None and result.noticeSnapshot.complete is True
        )
        snapshot["leaseId"] = "f" * 64
        with pytest.raises(HTTPException):
            await read_session_notice_result(
                manager, session, db=store, delivery=service
            )
        result = await read_session_notice_result_for_snapshot(
            manager, session, db=store, delivery=service
        )
        assert result.noticeSnapshot is None and result.notices == []

        async def offline(*args, **kwargs):
            raise ConnectorOfflineError("offline")

        manager.request = offline
        result = await read_session_notice_result_for_snapshot(
            manager, session, db=store, delivery=service
        )
        assert result.noticeSnapshot is None
        manager.request = request
        response.pop("noticeSnapshot")
        assert (
            await read_session_notice_result(manager, session)
        ).noticeSnapshot is None

    asyncio.run(exercise())


def test_real_http_envelope_on_both_routes_and_stale_lease_rejected(
    tmp_path, monkeypatch
):
    from test_backend_mvp import create_connector_and_session, make_client

    with make_client(tmp_path) as client:
        client.headers["X-AA-Client-Features"] = "opencode-ui-v1"
        _, token, session_id, headers = create_connector_and_session(
            client, runtime="opencode"
        )
        auth = {"Authorization": f"Bearer {token}"}
        admitted = client.post(
            "/connector/notice-delivery",
            json={
                "deliveryVersion": 1,
                "items": [item(runtimeId="opencode", sessionId=session_id)],
            },
            headers=auth,
        )
        assert admitted.status_code == 200, admitted.text
        snapshot = envelope(admitted.json()["results"][0]["leaseId"])
        snapshot["scope"].update(runtimeId="opencode", sessionId=session_id)
        original = client.app.state.rpc.request

        async def request(connector_id, method, params, **kwargs):
            if method == "session.notices":
                return {"notices": [], "noticeSnapshot": snapshot}
            return await original(connector_id, method, params, **kwargs)

        monkeypatch.setattr(client.app.state.rpc, "request", request)
        for route in ["runtime/notices", "snapshot"]:
            response = client.get(f"/sessions/{session_id}/{route}", headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["noticeSnapshot"]["complete"] is True
            assert response.json()["noticeSnapshot"]["scope"]["sessionId"] == session_id
        snapshot["leaseId"] = "f" * 64
        assert (
            client.get(
                f"/sessions/{session_id}/runtime/notices", headers=headers
            ).status_code
            == 502
        )
        response = client.get(f"/sessions/{session_id}/snapshot", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["noticeSnapshot"] is None


def test_authority_backend_failure_is_null_but_cancellation_propagates():
    from types import SimpleNamespace

    from redis.exceptions import ConnectionError as RedisConnectionError

    async def exercise():
        service, _ = services(False)
        store = Store()
        session = SimpleNamespace(
            id="s",
            runtime="opencode",
            runtimeId="rti_o",
            connectorId="c",
            externalSessionId=None,
        )
        lease = (await send(service, store, item())).leaseId

        async def request(*args, **kwargs):
            return {"notices": [], "noticeSnapshot": envelope(lease)}

        manager = SimpleNamespace(request=request)

        async def broken(*args, **kwargs):
            raise RedisConnectionError("sensitive transport detail")

        service.validate_snapshot = broken
        result = await read_session_notice_result_for_snapshot(
            manager, session, db=store, delivery=service
        )
        assert result.noticeSnapshot is None
        with pytest.raises(HTTPException) as error:
            await read_session_notice_result(
                manager, session, db=store, delivery=service
            )
        assert error.value.status_code == 503
        assert "sensitive" not in str(error.value.detail)

        async def cancelled(*args, **kwargs):
            raise asyncio.CancelledError()

        service.validate_snapshot = cancelled
        with pytest.raises(asyncio.CancelledError):
            await read_session_notice_result_for_snapshot(
                manager, session, db=store, delivery=service
            )

    asyncio.run(exercise())


def test_public_normalization_budget_is_revalidated_before_complete_authority():
    notice = opened("a" * 64)["notice"]
    notice["title"] = ""
    notice["title"] = "x" * (128 * 1024 - len(snapshot_json(notice)))
    raw = envelope("a" * 64, [notice])
    assert len(snapshot_json(notice)) == 128 * 1024
    assert validate_notice_snapshot(raw) is raw
    with pytest.raises(ValidationError):
        NoticeSnapshot.model_validate(raw)
    notice["title"] = notice["title"][:-2048]
    public = NoticeSnapshot.model_validate(raw).model_dump(mode="json", by_alias=True)
    assert validate_notice_snapshot(public) is public
