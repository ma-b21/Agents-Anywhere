from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from agent_server.api import sessions
from agent_server.core.models import (
    MessageCreateRequest,
    SessionCreateAndStartRequest,
    SessionSelectionPatchRequest,
    SessionSteerRequest,
    SessionView,
)
from agent_server.infra.connector_rpc import ConnectorOfflineError, ConnectorRpcError
from agent_server.infra.redis_coordinator import RedisCoordinator
from agent_server.services.session_control import SessionControl
from agent_server.services.session_run import (
    SessionRunConflictError,
    SessionRunInvalidConfigError,
    SessionRunService,
    SessionRunUpstreamError,
)


def session_view(*, runtime="opencode", external_id="ses_native", takeover=True):
    return SessionView(
        id="platform_session",
        projectId="project_owned",
        connectorId="connector_owned",
        runtime=runtime,
        runtimeId="rti_owned",
        externalSessionId=external_id,
        cwd="C:/workspace",
        connectorStatus="online",
        status="idle",
        takeover=takeover,
        updatedSeq=1,
    )


def create_result(**changes):
    return {
        "sessionId": "platform_session",
        "runtime": "opencode",
        "runtimeId": "rti_owned",
        "externalSessionId": "ses_native",
        "created": True,
        "accepted": True,
        "deliveryStatus": "accepted",
        **changes,
    }


def state_result(status="idle", **metadata):
    return {
        "state": {
            "sessionId": "platform_session",
            "runtime": "opencode",
            "runtimeId": "rti_owned",
            "externalSessionId": "ses_native",
            "status": status,
            "metadata": {"stateCalibrated": True, **metadata},
        }
    }


@pytest.mark.parametrize("field,value", [
    ("processActive", True), ("inboxCount", 0), ("blockingPending", True),
])
def test_runtime_refresh_observes_opencode_activity_even_when_running(field, value):
    state = sessions.SessionRuntimeState(
        **state_result("running", processActive=False, inboxCount=1, blockingPending=False)["state"],
        updatedSeq=1, createdAt="2026-12-24T00:00:00Z", updatedAt="2026-12-24T00:00:00Z",
    )
    changed = state.model_copy(update={"metadata": {**state.metadata, field: value}})
    assert not sessions.runtime_state_semantically_equal(state, changed)
    observed = state.model_copy(update={"metadata": {**state.metadata, "tick": 2}})
    assert sessions.runtime_state_semantically_equal(state, observed)
    assert sessions.runtime_state_semantically_equal(
        state.model_copy(update={"runtime": "codex"}),
        changed.model_copy(update={"runtime": "codex"}),
    )


def make_service(
    *, result=None, native_state=None, runtime="opencode", honor_allocated_id=False
):
    current = session_view(runtime=runtime)

    async def lookup(session_id, **_kwargs):
        if session_id.startswith("opencode-") and session_id != current.id:
            raise KeyError(session_id)
        return current

    store = SimpleNamespace(
        get_connector=AsyncMock(return_value=SimpleNamespace(userId="owner")),
        get_session=AsyncMock(side_effect=lookup),
        start_active_run=AsyncMock(),
        clear_active_run=AsyncMock(),
        get_protocol_capabilities=AsyncMock(
            return_value={"revision": 1, "capabilities": []}
        ),
    )

    async def create_session(**values):
        nonlocal current
        current = session_view(
            runtime=values["runtime"],
            external_id=None,
            takeover=values["takeover"],
        )
        current = current.model_copy(
            update={
                "status": values.get("initial_status", "idle"),
                **({"id": values["session_id"]} if honor_allocated_id else {}),
            }
        )
        return current

    async def upsert(**values):
        nonlocal current
        current = current.model_copy(
            update={"externalSessionId": values["external_session_id"]}
        )
        return current

    async def set_takeover(_session_id, takeover):
        nonlocal current
        current = current.model_copy(update={"takeover": takeover})
        return current

    store.create_session = AsyncMock(side_effect=create_session)
    store.upsert_connector_session = AsyncMock(side_effect=upsert)
    store.set_takeover = AsyncMock(side_effect=set_takeover)

    async def request(_connector_id, method, _params, **_kwargs):
        if method == "session.state":
            return state_result() if native_state is None else native_state
        if isinstance(result, Exception):
            raise result
        return (
            create_result(sessionId=_params["sessionId"]) if result is None else result
        )

    manager = SimpleNamespace(
        is_online=AsyncMock(return_value=True),
        request=AsyncMock(side_effect=request),
    )
    service = SessionRunService(store, manager, SimpleNamespace())
    service._validate_project_binding = AsyncMock(
        return_value=("project_owned", "C:/workspace")
    )
    service._require_runtime_instance = AsyncMock()
    service._require_runtime_capability = AsyncMock()
    service._require_session_capability = AsyncMock()
    service._ensure_session_runtime_running = AsyncMock()
    return service, store, manager


def create_payload():
    return SessionCreateAndStartRequest(
        connectorId="connector_owned",
        projectId="project_owned",
        runtime="opencode",
        runtimeId="rti_owned",
        content="hello",
        clientMessageId="client_message",
    )


@pytest.mark.parametrize(
    "result,expected_takeover",
    [
        (create_result(), True),
        (
            create_result(
                ok=False,
                accepted=False,
                code="opencode_prompt_failed",
                deliveryStatus="rejected",
            ),
            True,
        ),
        (
            create_result(
                ok=False,
                accepted=False,
                code="opencode_delivery_unknown",
                deliveryStatus="unknown",
            ),
            True,
        ),
        (
            create_result(
                ok=False,
                created=False,
                accepted=False,
                code="opencode_create_result_unknown",
                deliveryStatus="unknown",
            ),
            False,
        ),
    ],
)
def test_create_preserves_binding_and_grants_only_confirmed_native_creation(
    result, expected_takeover
):
    service, store, _ = make_service(result=result)
    response = asyncio.run(
        service.create_and_start_session(create_payload(), user_id="owner")
    )
    assert response["session"].id == "platform_session"
    assert response["session"].externalSessionId == "ses_native"
    assert response["session"].takeover is expected_takeover
    assert response["connectorResult"] == result
    assert store.create_session.call_args.kwargs["takeover"] is False
    assert bool(store.set_takeover.await_count) is expected_takeover
    # An inbox ACK is not a started execution; its outcome may already have
    # arrived through ingest before the operation returns.
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


@pytest.mark.parametrize(
    "result",
    [
        [],
        create_result(sessionId="other_session"),
        create_result(runtime="codex"),
        create_result(runtimeId="other_runtime"),
        create_result(externalSessionId="other_id"),
        create_result(externalSessionId=None),
        create_result(created=1),
        create_result(created=False),
        create_result(accepted=False),
        create_result(deliveryStatus="rejected"),
        {key: value for key, value in create_result().items() if key != "runtimeId"},
    ],
)
def test_invalid_create_result_keeps_platform_identity_without_takeover(result):
    service, store, _ = make_service(result=result)
    response = asyncio.run(
        service.create_and_start_session(create_payload(), user_id="owner")
    )
    assert response["session"].id == "platform_session"
    assert response["session"].takeover is False
    assert response["session"].status == "blocked"
    assert response["connectorResult"]["code"] == "opencode_create_result_unknown"
    store.set_takeover.assert_not_awaited()
    store.upsert_connector_session.assert_not_awaited()
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    [
        ConnectorOfflineError("offline"),
        ConnectorRpcError("failed", "failed"),
        TimeoutError(),
    ],
)
def test_create_rpc_uncertainty_returns_same_platform_session_for_recovery(failure):
    service, store, _ = make_service(result=failure)
    response = asyncio.run(
        service.create_and_start_session(create_payload(), user_id="owner")
    )
    assert response["session"].id == "platform_session"
    assert response["session"].takeover is False
    assert response["connectorResult"]["deliveryStatus"] == "unknown"
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


def test_unknown_create_result_preserves_newer_native_terminal_observation():
    service, store, manager = make_service()

    async def request(*_args, **_kwargs):
        # Simulate read-sync binding and final state arriving before the RPC
        # deadline. Its confirmed terminal must not become a placeholder idle.
        observed = await store.upsert_connector_session(
            external_session_id="ses_native"
        )
        observed.status = "error"
        raise TimeoutError()

    manager.request.side_effect = request
    response = asyncio.run(
        service.create_and_start_session(create_payload(), user_id="owner")
    )
    assert response["session"].status == "error"
    assert response["session"].externalSessionId == "ses_native"
    assert response["session"].takeover is False
    assert response["connectorResult"]["deliveryStatus"] == "unknown"
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


@pytest.mark.parametrize(
    "content", ["  ", "x" * 262145, "\ud800"], ids=["blank", "oversize", "invalid"]
)
def test_invalid_create_before_any_platform_mutation(content):

    service, store, manager = make_service()
    payload = create_payload().model_copy(update={"content": content})
    with pytest.raises(SessionRunInvalidConfigError):
        asyncio.run(service.create_and_start_session(payload, user_id="owner"))
    store.create_session.assert_not_awaited()
    manager.request.assert_not_awaited()


def live_capabilities(**overrides):
    scope = {"runtime": "opencode", "runtimeId": "rti_owned"}
    return {
        **scope,
        "capabilitySet": {
            **scope,
            "revision": 2,
            "capabilities": [
                {
                    **scope,
                    "scope": "runtime",
                    "capabilityId": "session.send_message",
                    "available": True,
                    "supported": True,
                    "allowed": True,
                    **overrides,
                }
            ],
        },
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"available": False},
        {"allowed": False},
        {"supported": False},
        {"runtimeId": "other"},
        {"runtime": "codex"},
        {"scope": "session"},
        {"sessionId": "other"},
        {"capabilityId": "runtime.config"},
    ],
)
def test_create_requires_native_write_availability_before_platform_mutation(changes):
    service, store, manager = make_service()
    service._require_runtime_capability = (
        SessionRunService._require_runtime_capability.__get__(service)
    )
    manager.request.side_effect = None
    manager.request.return_value = live_capabilities(**changes)
    with pytest.raises(SessionRunConflictError, match="capability is unavailable"):
        asyncio.run(service.create_and_start_session(create_payload(), user_id="owner"))
    store.create_session.assert_not_awaited()
    assert [call.args[1] for call in manager.request.await_args_list] == [
        "runtime.capabilities"
    ]


def test_real_live_capability_admits_creation_despite_empty_discovery_and_coalesces_retry():
    async def scenario():
        service, store, manager = make_service(honor_allocated_id=True)
        service._require_runtime_capability = (
            SessionRunService._require_runtime_capability.__get__(service)
        )

        async def request(_connector, method, params, **_kwargs):
            if method == "runtime.capabilities":
                return live_capabilities()
            assert method == "session.create"
            if "runtimeOptions" not in params:
                raise TimeoutError()
            assert params["runtimeOptions"] == {"reconcileOnly": True}
            return create_result(sessionId=params["sessionId"])

        manager.request.side_effect = request
        first, second = await asyncio.gather(
            *(
                service.create_and_start_session(create_payload(), user_id="owner")
                for _ in range(2)
            )
        )
        assert first["session"].id == second["session"].id
        assert (
            first["session"].id.startswith("opencode-")
            and len(first["session"].id) == 73
        )
        assert first["connectorResult"]["deliveryStatus"] == "unknown"
        assert second["connectorResult"]["deliveryStatus"] == "accepted"
        assert second["session"].externalSessionId == "ses_native"
        store.create_session.assert_awaited_once()
        store.set_takeover.assert_not_awaited()
        store.get_protocol_capabilities.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "native_state",
    [
        [],
        {"state": None},
        {"state": {}},
        state_result("disconnected"),
        state_result("idle", stateCalibrated=False),
        state_result("future_status"),
        state_result([]),
        state_result(None),
        {"state": {**state_result()["state"], "metadata": None}},
    ],
)
def test_unknown_opencode_state_is_not_treated_as_idle(native_state):
    service, store, manager = make_service(native_state=native_state)
    with pytest.raises((SessionRunConflictError, SessionRunUpstreamError)):
        asyncio.run(
            service.send_message(
                "platform_session",
                MessageCreateRequest(content="retry", clientMessageId="test-id"),
                user_id="owner",
            )
        )
    assert [call.args[1] for call in manager.request.await_args_list] == [
        "session.state"
    ]
    store.start_active_run.assert_not_awaited()


@pytest.mark.parametrize(
    "status", ["pending", "waiting", "running", "stopping", "waiting_approval"]
)
def test_pending_or_waiting_opencode_input_is_not_allowed_as_idle(status):
    service, _, manager = make_service(native_state=state_result(status))
    with pytest.raises(SessionRunConflictError, match=f"session is {status}"):
        asyncio.run(
            service.send_message(
                "platform_session",
                MessageCreateRequest(content="next", clientMessageId="test-id"),
                user_id="owner",
            )
        )
    assert [call.args[1] for call in manager.request.await_args_list] == [
        "session.state"
    ]


@pytest.mark.parametrize("status", ["idle", "error"])
def test_native_terminal_allows_retry_without_fabricating_an_active_run(status):
    service, store, manager = make_service(native_state=state_result(status))
    response = asyncio.run(
        service.send_message(
            "platform_session",
            MessageCreateRequest(content="retry", clientMessageId="test-id"),
            user_id="owner",
        )
    )
    assert response.ok is True
    assert [call.args[1] for call in manager.request.await_args_list] == [
        "session.state",
        "session.send_message",
    ]
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


def test_failed_admission_does_not_clear_an_execution_observed_through_ingest():
    service, store, _ = make_service(
        result=create_result(ok=False, code="opencode_delivery_unknown")
    )
    with pytest.raises(SessionRunConflictError):
        asyncio.run(
            service.send_message(
                "platform_session",
                MessageCreateRequest(content="retry", clientMessageId="test-id"),
                user_id="owner",
            )
        )
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


@pytest.mark.parametrize("interrupted", [True, False])
def test_interrupt_ack_never_clears_opencode_active_run(interrupted):
    service, store, _ = make_service(
        result=create_result(interrupted=interrupted, status="stopping")
    )
    response = asyncio.run(
        service.interrupt_session("platform_session", user_id="owner")
    )
    assert response.result["interrupted"] is interrupted
    store.clear_active_run.assert_not_awaited()


@pytest.mark.parametrize("operation", ["send", "steer", "interrupt"])
@pytest.mark.parametrize(
    "result,expected_error",
    [
        ([], SessionRunUpstreamError),
        ({"accepted": True, "deliveryStatus": "accepted"}, SessionRunUpstreamError),
        (create_result(sessionId="other_session"), SessionRunUpstreamError),
        (create_result(runtimeId="rti_other"), SessionRunUpstreamError),
        (create_result(externalSessionId="ses_other"), SessionRunUpstreamError),
        (
            create_result(ok=False, code="opencode_delivery_unknown"),
            SessionRunConflictError,
        ),
    ],
)
def test_opencode_operation_failure_or_wrong_binding_is_not_reported_as_success(
    operation, result, expected_error
):
    service, store, _ = make_service(
        result=result,
        native_state=state_result("running" if operation == "steer" else "idle"),
    )
    if operation == "interrupt":
        request = service.interrupt_session("platform_session", user_id="owner")
    elif operation == "steer":
        request = service.steer_session(
            "platform_session",
            SessionSteerRequest(content="steer", clientMessageId="test-id"),
            user_id="owner",
        )
    else:
        request = service.send_message(
            "platform_session",
            MessageCreateRequest(content="next", clientMessageId="test-id"),
            user_id="owner",
        )
    with pytest.raises(expected_error):
        asyncio.run(request)
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


@pytest.mark.parametrize("operation", ["send", "steer", "interrupt"])
def test_opencode_success_requires_native_admission_or_interrupt_ack(operation):
    service, store, _ = make_service(
        result=create_result(accepted=False, interrupted=1, status="idle"),
        native_state=state_result("running" if operation == "steer" else "idle"),
    )
    if operation == "interrupt":
        request = service.interrupt_session("platform_session", user_id="owner")
    elif operation == "steer":
        request = service.steer_session(
            "platform_session",
            SessionSteerRequest(content="steer", clientMessageId="test-id"),
            user_id="owner",
        )
    else:
        request = service.send_message(
            "platform_session",
            MessageCreateRequest(content="next", clientMessageId="test-id"),
            user_id="owner",
        )
    with pytest.raises(SessionRunUpstreamError, match="acknowledgement"):
        asyncio.run(request)
    store.clear_active_run.assert_not_awaited()


def test_steer_native_admission_does_not_fabricate_an_execution():
    service, store, _ = make_service(native_state=state_result("running"))
    response = asyncio.run(
        service.steer_session(
            "platform_session",
            SessionSteerRequest(content="steer", clientMessageId="test-id"),
            user_id="owner",
        )
    )
    assert response.ok is True
    assert response.result["accepted"] is True
    store.start_active_run.assert_not_awaited()
    store.clear_active_run.assert_not_awaited()


@pytest.mark.parametrize("status", ["idle", "error", "pending", "waiting", "stopping"])
def test_steer_requires_running_native_state(status):
    service, _, manager = make_service(native_state=state_result(status))
    with pytest.raises(SessionRunConflictError, match="not running"):
        asyncio.run(
            service.steer_session(
                "platform_session",
                SessionSteerRequest(content="steer", clientMessageId="test-id"),
                user_id="owner",
            )
        )
    assert [call.args[1] for call in manager.request.await_args_list] == [
        "session.state"
    ]


@pytest.mark.parametrize("takeover", [True, False])
def test_opencode_takeover_rpc_uses_real_native_and_runtime_binding(takeover):
    manager = SimpleNamespace(
        request=AsyncMock(
            return_value=create_result(
                takeover=takeover, releaseStatus="retained" if takeover else "released"
            )
        )
    )
    asyncio.run(
        sessions._sync_runtime_takeover(session_view(), manager, takeover=takeover)
    )
    manager.request.assert_awaited_once_with(
        "connector_owned",
        "session.takeover.set",
        {
            "runtime": "opencode",
            "runtimeId": "rti_owned",
            "sessionId": "platform_session",
            "externalSessionId": "ses_native",
            "takeover": takeover,
        },
        timeout=30,
    )


@pytest.mark.parametrize(
    "result",
    [
        create_result(ok=False, takeover=True, releaseStatus="retained"),
        create_result(takeover=True, releaseStatus=[]),
        create_result(takeover=False, releaseStatus="released"),
        create_result(
            sessionId="other_session", takeover=True, releaseStatus="retained"
        ),
        create_result(
            externalSessionId="ses_other", takeover=True, releaseStatus="retained"
        ),
        {"takeover": True, "releaseStatus": "retained"},
    ],
)
def test_rejected_opencode_takeover_is_not_persisted(result, monkeypatch):
    service, store, manager = make_service(result=result)
    manager.request = AsyncMock(return_value=result)

    @asynccontextmanager
    async def session_fence(_session_id):
        yield

    monkeypatch.setattr(sessions, "_publish_session_protocol_update", AsyncMock())
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            sessions.enable_takeover(
                "platform_session",
                user_id="owner",
                db=store,
                manager=manager,
                broker=SimpleNamespace(),
                runtime_state_cache=SimpleNamespace(),
                timeline_write_buffer=SimpleNamespace(session_fence=session_fence),
                session_control=service._session_control,
            )
        )
    assert error.value.status_code == 502
    store.set_takeover.assert_not_awaited()


def test_open_code_missing_binding_cannot_be_taken_over_but_can_be_revoked():
    manager = SimpleNamespace(request=AsyncMock())
    native_unknown = session_view(external_id=None, takeover=False)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            sessions._sync_runtime_takeover(native_unknown, manager, takeover=True)
        )
    assert error.value.status_code == 409
    asyncio.run(
        sessions._sync_runtime_takeover(native_unknown, manager, takeover=False)
    )
    manager.request.assert_not_awaited()


def test_late_create_ack_cannot_override_a_concurrent_takeover_revocation(monkeypatch):
    async def scenario():
        service, store, manager = make_service(honor_allocated_id=True)
        native_started = asyncio.Event()
        finish_native_create = asyncio.Event()
        platform_create = store.create_session.side_effect

        async def checked_platform_create(**values):
            # The control lock must precede the first committed platform row.
            key = service._session_control._name(values["session_id"])
            assert service._session_control._coordinator._local_locks[key].locked()
            return await platform_create(**values)

        store.create_session.side_effect = checked_platform_create

        async def request(_connector_id, method, params, **_kwargs):
            if method == "session.create":
                native_started.set()
                await finish_native_create.wait()
                return create_result(sessionId=params["sessionId"])
            assert method == "session.takeover.set"
            # The route rereads binding after waiting, not before creation.
            assert params["externalSessionId"] == "ses_native"
            return create_result(
                sessionId=params["sessionId"], takeover=False, releaseStatus="released"
            )

        manager.request.side_effect = request

        @asynccontextmanager
        async def timeline_fence(_session_id):
            yield

        monkeypatch.setattr(sessions, "_publish_session_protocol_update", AsyncMock())
        create = asyncio.create_task(
            service.create_and_start_session(create_payload(), user_id="owner")
        )
        await native_started.wait()
        placeholder = await store.get_session("unused")
        assert placeholder.status == "blocked"
        assert placeholder.takeover is False
        revoke = asyncio.create_task(
            sessions.disable_takeover(
                placeholder.id,
                user_id="owner",
                db=store,
                manager=manager,
                broker=SimpleNamespace(),
                runtime_state_cache=SimpleNamespace(),
                timeline_write_buffer=SimpleNamespace(session_fence=timeline_fence),
                session_control=service._session_control,
            )
        )
        await asyncio.sleep(0)
        assert not revoke.done()
        store.set_takeover.assert_not_awaited()
        finish_native_create.set()
        created, revoked = await asyncio.gather(create, revoke)
        assert created["session"].id == placeholder.id
        assert revoked.session.takeover is False
        assert [call.args[1] for call in store.set_takeover.await_args_list] == [
            True,
            False,
        ]
        assert (await store.get_session(placeholder.id)).takeover is False

    asyncio.run(scenario())


def test_cancelled_create_never_runs_a_late_finish_or_grants_takeover():
    async def scenario():
        service, store, manager = make_service(honor_allocated_id=True)
        native_started = asyncio.Event()

        async def request(*_args, **_kwargs):
            native_started.set()
            await asyncio.Event().wait()

        manager.request.side_effect = request
        create = asyncio.create_task(
            service.create_and_start_session(create_payload(), user_id="owner")
        )
        await native_started.wait()
        placeholder = await store.get_session("unused")
        create.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create
        store.set_takeover.assert_not_awaited()
        store.upsert_connector_session.assert_not_awaited()
        assert placeholder.status == "blocked"
        assert placeholder.takeover is False
        # Cancellation releases only the control lane; no callback can finish
        # creation after another ownership operation acquires it.
        async with service._session_control.fence(placeholder.id):
            assert (await store.get_session(placeholder.id)).takeover is False

    asyncio.run(scenario())


def test_lost_distributed_control_token_cannot_finish_creation():
    from fakeredis.aioredis import FakeRedis

    async def scenario():
        redis = FakeRedis(decode_responses=True)
        coordinator = RedisCoordinator(client=redis)
        service, store, manager = make_service(honor_allocated_id=True)
        service._session_control = SessionControl(coordinator)

        async def request(_connector_id, _method, params, **_kwargs):
            key, _ = coordinator.lock_fence(
                service._session_control._name(params["sessionId"])
            )
            await redis.set(key, "replacement-owner")
            return create_result(sessionId=params["sessionId"])

        manager.request.side_effect = request
        try:
            with pytest.raises(
                RuntimeError, match="ownership was lost|no longer owned"
            ):
                await service.create_and_start_session(
                    create_payload(), user_id="owner"
                )
            store.set_takeover.assert_not_awaited()
            store.upsert_connector_session.assert_not_awaited()
            assert (await store.get_session("unused")).takeover is False
        finally:
            await redis.aclose()

    asyncio.run(scenario())


def test_repository_preserves_preallocated_placeholder_and_legacy_defaults(tmp_path):
    from sqlalchemy import insert

    from agent_server.infra.db import connectors
    from agent_server.infra.db.migrations import upgrade_database
    from agent_server.infra.repositories.facade import Store

    path = tmp_path / "opencode-control.sqlite3"
    upgrade_database(db_url=f"sqlite+aiosqlite:///{path}")

    async def scenario():
        store = Store(path)
        try:
            await store.create_user(user_id="owner", password="test-password")
            async with store.engine.begin() as connection:
                await connection.execute(
                    insert(connectors).values(
                        id="connector_owned",
                        user_id="owner",
                        name="test",
                        status="online",
                        token_hash="test-hash",
                        token_prefix="test",
                        created_at="2026-11-25T00:00:00Z",
                        updated_at="2026-11-25T00:00:00Z",
                    )
                )
            project = await store.create_project(
                user_id="owner",
                connector_id="connector_owned",
                name="workspace",
                workspace_path="C:/workspace",
            )
            common = {
                "connector_id": "connector_owned",
                "user_id": "owner",
                "project_id": project.id,
                "external_session_id": None,
                "title": None,
                "cwd": project.workspacePath,
            }
            placeholder = await store.create_session(
                **common,
                runtime="opencode",
                runtime_id="rti_owned",
                session_id="sess_preallocated",
                initial_status="blocked",
            )
            assert placeholder.id == "sess_preallocated"
            assert placeholder.status == "blocked"
            assert placeholder.takeover is False
            reloaded = await store.get_session(placeholder.id, user_id="owner")
            assert reloaded.status == "blocked"
            legacy = await store.create_session(**common, runtime="codex")
            assert legacy.id.startswith("sess_")
            assert legacy.id != placeholder.id
            assert legacy.status == "idle"
        finally:
            await store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("runtime", ["codex", "claude", "dsh"])
def test_other_runtime_interrupt_cleanup_remains_unchanged(runtime):
    service, store, _ = make_service(runtime=runtime, result={"interrupted": True})
    asyncio.run(service.interrupt_session("platform_session", user_id="owner"))
    store.clear_active_run.assert_awaited_once_with("platform_session")


def test_existing_opencode_send_forwards_native_selection_tuple():
    service, store, manager = make_service()
    choices = {"agent": "plan", "model": 'opencode-model:["local","model/x","fast"]'}
    payload = MessageCreateRequest(
        content="next", clientMessageId="id", selections=choices
    )
    asyncio.run(service.send_message("platform_session", payload, user_id="owner"))
    assert manager.request.await_args.args[2]["selections"] == choices
    store.start_active_run.assert_not_awaited()
    other, _, other_manager = make_service(runtime="codex")
    with pytest.raises(SessionRunInvalidConfigError):
        asyncio.run(other.send_message("platform_session", payload, user_id="owner"))
    other_manager.request.assert_not_awaited()


@pytest.mark.parametrize(
    "choices",
    [
        {"permission": "full"},
        {"model": "x"},
        {"model": 'opencode-model:["a","x",true]'},
        {"agent": "bad\nname"},
    ],
)
def test_invalid_choices_do_not_leave_placeholder_or_call_runtime(choices):
    service, store, manager = make_service()
    new = create_payload()
    new.selections = choices
    with pytest.raises(SessionRunInvalidConfigError):
        asyncio.run(service.create_and_start_session(new, user_id="owner"))
    with pytest.raises(SessionRunInvalidConfigError):
        asyncio.run(
            service.send_message(
                "platform_session",
                MessageCreateRequest(
                    content="x", clientMessageId="id", selections=choices
                ),
                user_id="owner",
            )
        )
    store.create_session.assert_not_awaited()
    manager.request.assert_not_awaited()


@pytest.mark.parametrize(
    "content,client_id",
    [("x", None), (" ", "c"), ("x" * 262145, "c"), ("x", "a\n")],
    ids=["missing", "blank", "large", "control"],
)
def test_existing_messages_require_stable_id_and_content(content, client_id):
    service, _, manager = make_service(native_state=state_result("running"))
    for method, kind in (
        (service.send_message, MessageCreateRequest),
        (service.steer_session, SessionSteerRequest),
    ):
        with pytest.raises(SessionRunInvalidConfigError):
            asyncio.run(
                method(
                    "platform_session",
                    kind(content=content, clientMessageId=client_id),
                    user_id="owner",
                )
            )
    assert all(x.args[1] == "session.state" for x in manager.request.await_args_list)


@pytest.mark.parametrize(
    "change", ["ok", "wrong-model", "wrong-session", "missing-native", "empty"]
)
def test_selection_patch_requires_verified_state(change):
    reply = state_result()
    reply["state"]["selections"] = {"agent": "plan"}
    if change == "wrong-model":
        reply["state"]["selections"] = {"agent": "build"}
    if change == "wrong-session":
        reply["state"]["externalSessionId"] = "ses_other"
    if change == "missing-native":
        reply["state"].pop("externalSessionId")
    if change == "empty":
        reply = {}
    service, _, _ = make_service(result=reply)
    task = service.update_session_selections(
        "platform_session",
        SessionSelectionPatchRequest(selections={"agent": "plan"}),
        user_id="owner",
    )
    if change == "ok":
        state, _ = asyncio.run(task)
        assert state.selections["agent"] == "plan"
    else:
        with pytest.raises(SessionRunUpstreamError):
            asyncio.run(task)
