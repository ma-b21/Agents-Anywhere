from __future__ import annotations

from types import SimpleNamespace
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from agent_server.api import sessions
from agent_server.app import create_app
from agent_server.core.client_features import (
    MAX_CLIENT_FEATURES_BYTES,
    MAX_CLIENT_FEATURES_TOKENS,
    OPENCODE_UI_FEATURE,
    parse_client_features,
)
from agent_server.core.models import SessionView
from agent_server.deps import (
    current_user_id,
    get_device_runtime_service,
    get_rpc,
    get_session_run_service,
    get_session_runtime_state_cache,
    get_store,
    get_timeline_broker,
    get_timeline_write_buffer,
)
from agent_server.services.device_runtimes import (
    DeviceRuntimeConflictError,
    DeviceRuntimeNotFoundError,
    DeviceRuntimeService,
)
from agent_server.services.session_run import SessionRunService

AUTH = {"Authorization": "Bearer owner"}
FEATURES = {"X-AA-Client-Features": OPENCODE_UI_FEATURE}
CREATE = {
    "connectorId": "conn_owned",
    "projectId": "project_owned",
    "runtime": "opencode",
    "runtimeId": "rti_work",
}
WRITE_REQUESTS = (
    ("POST", "/sessions", {**CREATE, "externalSessionId": "native"}),
    ("POST", "/sessions/create-and-start", {**CREATE, "content": "hello"}),
    ("POST", "/sessions/s/runtime/messages", {"content": "hello"}),
    ("POST", "/sessions/s/runtime/steer", {"content": "steer"}),
    ("POST", "/sessions/s/runtime/interrupt", None),
    ("POST", "/sessions/s/takeover", None),
    ("DELETE", "/sessions/s/takeover", None),
    ("PATCH", "/sessions/s/runtime/selections", {"selections": {"agent": "plan"}}),
    ("POST", "/sessions/s/runtime/commands", {"command": "compact"}),
    (
        "POST",
        "/sessions/s/runtime/notices/form/respond",
        {"actionId": "submit", "input": {}},
    ),
)


@pytest.mark.parametrize(
    "lines,expected",
    [
        ([], frozenset()),
        ([OPENCODE_UI_FEATURE], frozenset({OPENCODE_UI_FEATURE})),
        (
            ["future-v2, opencode-ui-v1\t"],
            frozenset({"future-v2", OPENCODE_UI_FEATURE}),
        ),
        (
            ["future-v2", "opencode-ui-v1"],
            frozenset({"future-v2", OPENCODE_UI_FEATURE}),
        ),
        (["opencode-ui-v1,opencode-ui-v1"], frozenset({OPENCODE_UI_FEATURE})),
    ],
)
def test_feature_header_accepts_bounded_http_lists(lines, expected):
    assert parse_client_features(lines) == expected


@pytest.mark.parametrize(
    "lines",
    [
        [""],
        [" "],
        [",opencode-ui-v1"],
        ["opencode-ui-v1,"],
        ["OPENCODE-UI-V1"],
        ["opencode-ui-v1;enabled=true"],
        ["opencode-ui-v1\r\nother"],
        ["opencode-ui-v1\x00"],
        ["opencode-ui-v1,中文"],
        ["x" * 65],
        ["x" * (MAX_CLIENT_FEATURES_BYTES + 1)],
        ["x"] * (MAX_CLIENT_FEATURES_TOKENS + 1),
    ],
)
def test_feature_header_rejects_malformed_unbounded_or_non_ascii_lists(lines):
    assert parse_client_features(lines) is None


def make_client(runtime="opencode", *, legacy=False, replace_handlers=True):
    app = FastAPI()
    calls = SimpleNamespace(handlers=[], bindings=[], reads=[])
    runtime_id = runtime if legacy else "rti_work"
    session = SessionView(
        id="s",
        connectorId="conn_owned",
        runtime=runtime,
        runtimeId=runtime_id,
        connectorStatus="online",
        status="idle",
        takeover=True,
        updatedSeq=1,
    )

    async def auth(authorization: Annotated[str | None, Header()] = None):
        if authorization != "Bearer owner":
            raise HTTPException(401, "unauthorized")
        return "owner"

    async def get_session(session_id, *, user_id):
        calls.reads.append(("session", session_id, user_id))
        if session_id != "s" or user_id != "owner":
            raise KeyError(session_id)
        return session

    async def get_connector(connector_id):
        calls.reads.append(("connector", connector_id))
        if connector_id == "conn_other":
            return SimpleNamespace(userId="other")
        if connector_id != "conn_owned":
            raise KeyError(connector_id)
        return SimpleNamespace(userId="owner")

    async def routable(
        connector_id, *, runtime_type, runtime_id, user_id, ensure_running
    ):
        assert not ensure_running, "feature gate must never start a runtime"
        calls.bindings.append((connector_id, runtime_type, runtime_id, user_id))
        if connector_id != "conn_owned" or user_id != "owner":
            raise DeviceRuntimeNotFoundError("not found")
        if runtime_id not in {"rti_work", runtime}:
            raise DeviceRuntimeNotFoundError("not found")
        if runtime_type != runtime:
            raise DeviceRuntimeConflictError("runtime instance type mismatch")

    async def admitted():
        calls.handlers.append(True)
        return Response(status_code=204)

    if replace_handlers:
        # Reuse the actual route's gate dependencies, not a copied list of gates.
        # Missing-feature tests below additionally exercise the real operations.
        for route in sessions.router.routes:
            if isinstance(route, APIRoute):
                app.add_api_route(
                    route.path,
                    admitted,
                    methods=route.methods,
                    dependencies=[Depends(current_user_id), *route.dependencies],
                )
    else:
        app.include_router(sessions.router)
    app.dependency_overrides[current_user_id] = auth
    store = SimpleNamespace(
        get_session=get_session,
        get_connector=get_connector,
    )
    calls.store = store
    calls.session = session
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_device_runtime_service] = lambda: SimpleNamespace(
        ensure_session_routable=routable,
    )
    # Deliberately have no write/RPC methods: a gate failure must not get that far.
    for dependency in (
        get_rpc,
        get_session_run_service,
        get_session_runtime_state_cache,
        get_timeline_broker,
        get_timeline_write_buffer,
    ):
        app.dependency_overrides[dependency] = lambda: SimpleNamespace()
    return TestClient(app), calls


@pytest.mark.parametrize("method,path,payload", WRITE_REQUESTS)
def test_every_opencode_write_is_blocked_before_the_real_operation(
    method, path, payload
):
    client, calls = make_client(replace_handlers=False)
    response = client.request(method, path, headers=AUTH, json=payload)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == {
        "code": "client_upgrade_required",
        "message": "Upgrade this client to use OpenCode, or continue in the native client.",
        "requiredFeatures": [OPENCODE_UI_FEATURE],
    }
    assert len(calls.bindings) == 1


@pytest.mark.parametrize("method,path,payload", WRITE_REQUESTS)
def test_supported_request_passes_gate_but_does_not_replace_normal_operation_checks(
    method, path, payload
):
    client, calls = make_client()
    response = client.request(method, path, headers={**AUTH, **FEATURES}, json=payload)
    assert response.status_code == 204, response.text
    assert len(calls.handlers) == 1
    assert len(calls.bindings) == 1


@pytest.mark.parametrize("runtime", ["codex", "claude", "dsh"])
@pytest.mark.parametrize("method,path,payload", WRITE_REQUESTS)
def test_other_runtimes_do_not_require_the_new_header(runtime, method, path, payload):
    client, calls = make_client(runtime)
    if path in {"/sessions", "/sessions/create-and-start"}:
        payload = {**payload, "runtime": runtime}
    response = client.request(method, path, headers=AUTH, json=payload)
    assert response.status_code == 204, response.text
    assert len(calls.handlers) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_session_header_uses_stored_runtime_not_query_runtime(legacy):
    client, calls = make_client(legacy=legacy)
    response = client.post(
        "/sessions/s/runtime/messages?runtime=codex&runtimeId=codex",
        headers=AUTH,
        json={"content": "hello"},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "client_upgrade_required"
    assert not calls.handlers


@pytest.mark.parametrize("path", ["/sessions", "/sessions/create-and-start"])
def test_creation_runtime_spoof_is_rejected_by_actual_instance_binding(path):
    client, calls = make_client()
    payload = {**CREATE, "runtime": "codex", "content": "hello"}
    if path == "/sessions":
        payload.pop("content")
        payload["externalSessionId"] = "native"
    response = client.post(path, headers={**AUTH, **FEATURES}, json=payload)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "runtime_conflict"
    assert not calls.handlers


@pytest.mark.parametrize("features", [{}, FEATURES])
def test_feature_claim_does_not_bypass_authentication_or_ownership(features):
    client, calls = make_client()
    response = client.post("/sessions/s/runtime/interrupt", headers=features)
    assert response.status_code == 401
    assert not calls.reads and not calls.bindings
    headers = {**AUTH, **features}
    response = client.post("/sessions/other/runtime/interrupt", headers=headers)
    assert response.status_code == 404
    response = client.post(
        "/sessions/create-and-start",
        headers=headers,
        json={**CREATE, "connectorId": "conn_other", "content": "hello"},
    )
    assert response.status_code == 404
    assert not calls.bindings and not calls.handlers


def test_invalid_headers_fail_closed_for_opencode_but_do_not_change_codex():
    for runtime, expected in (("opencode", 409), ("codex", 204)):
        client, calls = make_client(runtime)
        response = client.post(
            "/sessions/s/runtime/interrupt",
            headers={**AUTH, "X-AA-Client-Features": "opencode-ui-v1,"},
        )
        assert response.status_code == expected
        assert bool(calls.handlers) is (runtime == "codex")


def test_repeated_header_lines_are_combined_and_features_are_per_request():
    client, calls = make_client()
    response = client.post(
        "/sessions/s/runtime/interrupt",
        headers=[
            *AUTH.items(),
            ("x-aa-client-features", "future-v2"),
            ("X-AA-Client-Features", OPENCODE_UI_FEATURE),
        ],
    )
    assert response.status_code == 204
    response = client.post("/sessions/s/runtime/interrupt", headers=AUTH)
    assert response.status_code == 409
    assert len(calls.handlers) == 1


@pytest.mark.parametrize(
    "path",
    [
        "/sessions/s/meta",
        "/sessions/s/snapshot",
        "/sessions/s/runtime/notices",
        "/sessions/s/runtime/catalogs/agent",
        "/sessions/s/runtime/catalogs/model",
    ],
)
def test_reads_remain_available_without_claiming_ui_support(path):
    client, calls = make_client()
    response = client.get(path, headers=AUTH)
    assert response.status_code == 204, response.text
    assert len(calls.handlers) == 1
    assert not calls.bindings


def test_openapi_creation_body_keeps_original_unnested_model():
    client, _ = make_client(replace_handlers=False)
    schema = client.get("/openapi.json").json()
    for path, model in (
        ("/sessions", "SessionCreateRequest"),
        ("/sessions/create-and-start", "SessionCreateAndStartRequest"),
    ):
        body = schema["paths"][path]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        assert body == {"$ref": f"#/components/schemas/{model}"}


@pytest.mark.parametrize("declared_type", ["opencode", "codex"])
def test_real_instance_service_checks_type_without_activation_or_rpc(declared_type):
    client, calls = make_client()
    reads = []

    async def get_device_runtime(connector_id, runtime_id, *, user_id):
        reads.append((connector_id, runtime_id, user_id))
        return {
            "connectorId": connector_id,
            "runtimeId": runtime_id,
            "runtimeType": "opencode",
            "name": "Work",
            "displayName": "Work",
            "typeDisplayName": "OpenCode",
            "present": True,
            "available": True,
            "reason": None,
            "configured": False,
            "active": False,
            "status": "stopped",
            "discovery": {},
            "uiSchema": {},
            "defaults": {},
            "capabilities": {},
            "config": None,
            "error": None,
            "lastDiscoveredAt": "2026-11-10T00:00:00Z",
            "createdAt": "2026-11-10T00:00:00Z",
            "updatedAt": "2026-11-10T00:00:00Z",
        }

    calls.store.get_device_runtime = get_device_runtime
    # No start/status-mutation/RPC methods: using ensure_running=True would fail.
    service = DeviceRuntimeService(calls.store, SimpleNamespace())
    client.app.dependency_overrides[get_device_runtime_service] = lambda: service
    response = client.post(
        "/sessions/create-and-start",
        headers=AUTH,
        json={**CREATE, "runtime": declared_type, "content": "hello"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == (
        "client_upgrade_required" if declared_type == "opencode" else "runtime_conflict"
    )
    assert reads == [("conn_owned", "rti_work", "owner")]
    assert not calls.handlers


def test_supported_feature_still_obeys_real_session_readonly_check():
    client, calls = make_client(replace_handlers=False)
    calls.session.takeover = False
    service = SessionRunService(calls.store, SimpleNamespace(), SimpleNamespace())
    client.app.dependency_overrides[get_session_run_service] = lambda: service
    response = client.post(
        "/sessions/s/runtime/messages",
        headers={**AUTH, **FEATURES},
        json={"content": "hello"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "session is read-only until takeover is enabled"


def test_existing_cors_configuration_allows_client_feature_header(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AGENT_SERVER_CORS_ORIGINS", "https://aa.example")
    # No lifespan: this only exercises real app middleware, with no Redis/RPC.
    client = TestClient(create_app(tmp_path / "cors.sqlite3"))
    response = client.options(
        "/api/v2/sessions/s/runtime/interrupt",
        headers={
            "Origin": "https://aa.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,x-aa-client-features",
        },
    )
    assert response.status_code == 200, response.text
    allowed = response.headers["access-control-allow-headers"].lower()
    assert "x-aa-client-features" in allowed
    assert response.headers["access-control-allow-origin"] == "https://aa.example"
