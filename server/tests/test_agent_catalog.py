from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from agent_server.api import connector_runtimes, sessions
from agent_server.core.models import SessionSelectionPatchRequest, SessionView
from agent_server.core.protocol import (
    ProtocolAgentCatalog,
    ProtocolCapabilitySet,
    ProtocolModelCatalog,
)
from agent_server.deps import (
    current_user_id,
    get_device_runtime_service,
    get_rpc,
    get_store,
)
from agent_server.infra.connector_rpc import ConnectorOfflineError, ConnectorRpcError
from agent_server.services.device_runtimes import DeviceRuntimeNotFoundError
from agent_server.services.effective_capabilities import (
    derive_session_effective_capabilities,
)
from agent_server.services.session_run import SessionRunConflictError, SessionRunService


class CatalogRpc:
    def __init__(self):
        self.calls = []
        self.error = None
        self.override = None

    async def request(self, connector_id, method, params, **kwargs):
        self.calls.append((connector_id, method, params))
        if self.error:
            raise self.error
        if self.override is not None:
            return self.override
        context = {"cwd": params.get("cwd"), "sessionId": params.get("sessionId")}
        if method == "runtime.agentCatalog":
            return {
                "catalog": {
                    "runtime": params["runtime"],
                    "runtimeId": params["runtimeId"],
                    "revision": 1,
                    "context": context,
                    "agents": [
                        {"id": "plan", "displayName": "Plan", "selectionId": "plan"}
                    ],
                }
            }
        return {
            "catalog": {
                "runtime": params["runtime"],
                **(
                    {"runtimeId": params["runtimeId"]}
                    if params["runtime"] != "codex"
                    else {}
                ),
                "revision": 1,
                "models": [],
                "context": context,
            }
        }


def make_client(runtime="opencode"):
    app = FastAPI()
    app.include_router(connector_runtimes.router)
    app.include_router(sessions.router)
    rpc = CatalogRpc()
    session = SessionView(
        id="aa_session",
        connectorId="conn_owned",
        connectorStatus="online",
        runtime=runtime,
        runtimeId="rti_work",
        externalSessionId="ses_native",
        cwd="D:/真实项目",
        status="idle",
        takeover=False,
        updatedSeq=1,
    )

    async def auth(authorization: str | None = Header(default=None)):
        if authorization != "Bearer test":
            raise HTTPException(401)
        return "owner"

    async def ensure(connector_id, runtime_id, *, user_id):
        if (
            connector_id != "conn_owned"
            or runtime_id != "rti_work"
            or user_id != "owner"
        ):
            raise DeviceRuntimeNotFoundError("not found")
        return SimpleNamespace(runtimeType=runtime, runtimeId=runtime_id, active=True, status="running")

    async def get_session(session_id, *, user_id):
        if session_id != "aa_session" or user_id != "owner":
            raise KeyError(session_id)
        return session

    app.dependency_overrides[current_user_id] = auth
    app.dependency_overrides[get_rpc] = lambda: rpc
    app.dependency_overrides[get_device_runtime_service] = lambda: SimpleNamespace(
        ensure_active_running=ensure, get_runtime=ensure
    )
    app.dependency_overrides[get_store] = lambda: SimpleNamespace(
        get_session=get_session
    )
    return TestClient(app), rpc


AUTH = {"Authorization": "Bearer test"}
BASE = "/connectors/conn_owned/runtimes/rti_work/catalogs"


def test_agent_catalog_is_authenticated_scoped_and_not_persisted_globally():
    client, rpc = make_client()
    assert client.get(BASE + "/agent").status_code == 401
    assert not rpc.calls
    for cwd in ("D:/项目 A", "D:/项目 B"):
        response = client.get(
            BASE + "/agent",
            headers=AUTH,
            params={"cwd": cwd, "query": "pl", "limit": 8, "refresh": "true"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["catalog"]["context"]["cwd"] == cwd
        assert rpc.calls[-1] == (
            "conn_owned",
            "runtime.agentCatalog",
            {
                "runtime": "opencode",
                "runtimeId": "rti_work",
                "cwd": cwd,
                "query": "pl",
                "limit": 8,
                "refresh": True,
            },
        )
    # No Store catalog methods exist on this fixture: the path is request-only.
    assert (
        client.get(
            BASE.replace("conn_owned", "conn_other") + "/agent", headers=AUTH
        ).status_code
        == 404
    )
    assert len(rpc.calls) == 2


@pytest.mark.parametrize("kind", ["agent", "model"])
def test_session_catalog_uses_authorized_binding_not_query_spoof(kind):
    client, rpc = make_client()
    response = client.get(
        f"/sessions/aa_session/runtime/catalogs/{kind}",
        headers=AUTH,
        params={
            "cwd": "/spoofed",
            "sessionId": "other",
            "externalSessionId": "other",
            "refresh": "true",
        },
    )
    assert response.status_code == 200, response.text
    assert rpc.calls[-1][2] == {
        "runtime": "opencode",
        "runtimeId": "rti_work",
        "limit": 200,
        "sessionId": "aa_session",
        "externalSessionId": "ses_native",
        "cwd": "D:/真实项目",
        "refresh": True,
    }
    assert (
        client.get(f"/sessions/other/runtime/catalogs/{kind}", headers=AUTH).status_code
        == 404
    )
    assert len(rpc.calls) == 1


def test_legacy_codex_model_request_and_fixture_dump_are_unchanged():
    client, rpc = make_client("codex")
    response = client.get("/sessions/aa_session/runtime/catalogs/model", headers=AUTH)
    assert response.status_code == 200, response.text
    assert rpc.calls[-1][2] == {
        "runtime": "codex",
        "runtimeId": "rti_work",
        "limit": 200,
    }
    original = {"runtime": "codex", "revision": 1, "models": []}
    assert (
        ProtocolModelCatalog.model_validate(original).model_dump(mode="json")
        == original
    )


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"cwd": ""},
        {"query": "x" * 513},
        {"cwd": "bad\x00path"},
    ],
)
def test_invalid_catalog_queries_never_reach_connector(params):
    client, rpc = make_client()
    assert client.get(BASE + "/agent", headers=AUTH, params=params).status_code == 422
    assert not rpc.calls


@pytest.mark.parametrize(
    "error,code",
    [
        (ConnectorOfflineError("offline"), 409),
        (ConnectorRpcError("runtime_unsupported", "unsupported"), 502),
    ],
)
def test_connector_failures_are_explicit(error, code):
    client, rpc = make_client()
    rpc.error = error
    response = client.get(BASE + "/agent", headers=AUTH)
    assert response.status_code == code


@pytest.mark.parametrize(
    "catalog",
    [
        {},
        {"runtime": "opencode", "runtimeId": "other", "revision": 0, "agents": []},
        {"runtime": "codex", "runtimeId": "rti_work", "revision": 0, "agents": []},
        {
            "runtime": "opencode",
            "runtimeId": "rti_work",
            "revision": 0,
            "agents": [{"id": "", "displayName": "X", "selectionId": "x"}],
        },
    ],
)
def test_invalid_or_wrong_instance_catalog_is_not_returned(catalog):
    client, rpc = make_client()
    rpc.override = {"catalog": catalog}
    assert client.get(BASE + "/agent", headers=AUTH).status_code == 502


def test_duplicate_agent_id_or_selection_is_rejected():
    agent = {"id": "plan", "displayName": "Plan", "selectionId": "plan"}
    with pytest.raises(ValueError, match="duplicate agent"):
        ProtocolAgentCatalog.model_validate(
            {
                "runtime": "opencode",
                "runtimeId": "rti_work",
                "revision": 0,
                "agents": [agent, agent],
            }
        )


def test_agent_capability_is_inherited_only_when_advertised_for_this_instance():
    session = SessionView(
        id="s",
        connectorId="conn_owned",
        connectorStatus="online",
        runtime="opencode",
        runtimeId="rti_work",
        status="idle",
        takeover=True,
        updatedSeq=1,
    )
    for source_id, expected in (("rti_work", True), ("rti_other", False)):
        facts = ProtocolCapabilitySet.model_validate(
            {
                "revision": 1,
                "capabilities": [
                    {
                        "capabilityId": "catalog.agent",
                        "scope": "runtime",
                        "runtime": "opencode",
                        "runtimeId": source_id,
                        "supported": True,
                        "available": True,
                        "allowed": True,
                    }
                ],
            }
        )
        result = derive_session_effective_capabilities(
            session=session, runtime_capabilities=facts
        )
        agents = [
            item for item in result.capabilities if item.capabilityId == "catalog.agent"
        ]
        assert bool(agents) is expected
        if agents:
            assert agents[0].available and agents[0].allowed


@pytest.mark.parametrize("kind", ["agent", "model"])
@pytest.mark.parametrize("scope", ["connector", "session"])
@pytest.mark.parametrize(
    "wrong",
    ["runtime", "runtimeId", "missingRuntimeId", "cwd", "sessionId", "missingContext"],
)
def test_new_catalog_rejects_wrong_or_missing_response_binding(kind, scope, wrong):
    client, rpc = make_client()
    context = {
        "cwd": "D:/真实项目",
        "sessionId": "aa_session" if scope == "session" else None,
    }
    catalog = {
        "runtime": "opencode",
        "runtimeId": "rti_work",
        "revision": 1,
        "context": context,
        "agents" if kind == "agent" else "models": [],
    }
    if wrong == "runtime":
        catalog["runtime"] = "codex"
    elif wrong == "runtimeId":
        catalog["runtimeId"] = "rti_other"
    elif wrong == "missingRuntimeId":
        del catalog["runtimeId"]
    elif wrong == "missingContext":
        del catalog["context"]
    else:
        context[wrong] = "other-project-or-session"
    rpc.override = {"catalog": catalog}
    path = (
        BASE + f"/{kind}"
        if scope == "connector"
        else f"/sessions/aa_session/runtime/catalogs/{kind}"
    )
    response = client.get(path, headers=AUTH, params={"cwd": "D:/真实项目"})
    assert response.status_code == 502, response.text
    assert response.json()["detail"]["code"] in {
        "invalid_runtime_catalog_scope",
        "invalid_runtime_catalog",
    }


@pytest.mark.parametrize("kind", ["agent", "model"])
def test_context_catalog_rejects_late_other_project_but_accepts_current(kind):
    client, rpc = make_client()
    path = BASE + f"/{kind}"
    first = client.get(path, headers=AUTH, params={"cwd": "D:/project-A"})
    assert first.status_code == 200
    rpc.override = {"catalog": first.json()["catalog"]}
    assert (
        client.get(path, headers=AUTH, params={"cwd": "D:/project-B"}).status_code
        == 502
    )
    rpc.override = None
    response = client.get(path, headers=AUTH, params={"cwd": "D:/project-B"})
    assert response.status_code == 200
    assert response.json()["catalog"]["context"]["cwd"] == "D:/project-B"


def test_legacy_no_context_model_stays_compatible_but_explicit_context_is_strict():
    client, rpc = make_client("codex")
    legacy = {"runtime": "codex", "revision": 1, "models": []}
    rpc.override = {"catalog": legacy}
    response = client.get(BASE + "/model", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["catalog"] == legacy
    assert (
        client.get(
            BASE + "/model", headers=AUTH, params={"cwd": "D:/project"}
        ).status_code
        == 502
    )
    rpc.override = {
        "catalog": {
            **legacy,
            "runtimeId": "rti_work",
            "context": {"cwd": "D:/project", "sessionId": None},
        }
    }
    assert (
        client.get(
            BASE + "/model", headers=AUTH, params={"cwd": "D:/project"}
        ).status_code
        == 200
    )


@pytest.mark.parametrize(
    "missing_or_false",
    ["missing", "supported", "available", "allowed", "wrongInstance"],
)
def test_agent_selection_uses_real_effective_capability_admission_before_activation(
    missing_or_false,
):
    async def exercise():
        session = SessionView(
            id="s",
            connectorId="c",
            connectorStatus="online",
            runtime="opencode",
            runtimeId="rti_work",
            externalSessionId="native",
            status="idle",
            takeover=True,
            updatedSeq=1,
        )
        calls = []

        async def get_session(session_id, *, user_id):
            assert (session_id, user_id) == ("s", "owner")
            return session

        async def online(connector_id):
            return True

        async def activate(*args, **kwargs):
            calls.append(("activate", kwargs))

        capability = {
            "capabilityId": "catalog.agent",
            "scope": "runtime",
            "runtime": "opencode",
            "runtimeId": "rti_work",
            "supported": True,
            "available": True,
            "allowed": True,
        }
        if missing_or_false in {"supported", "available", "allowed"}:
            capability[missing_or_false] = False
        if missing_or_false == "wrongInstance":
            capability["runtimeId"] = "rti_other"

        async def request(connector_id, method, params, **kwargs):
            calls.append((method, params))
            assert method == "session.capabilities"  # No selection update can pass.
            return {
                "capabilitySet": {
                    "revision": 1,
                    "capabilities": []
                    if missing_or_false == "missing"
                    else [capability],
                }
            }

        service = SessionRunService(
            SimpleNamespace(get_session=get_session),
            SimpleNamespace(is_online=online, request=request),
            SimpleNamespace(ensure_session_routable=activate),
        )
        with pytest.raises(SessionRunConflictError, match="catalog.agent"):
            await service.update_session_selections(
                "s",
                SessionSelectionPatchRequest(selections={"agent": "plan"}),
                user_id="owner",
            )
        assert [method for method, _ in calls] == ["session.capabilities"]

    asyncio.run(exercise())


def test_agent_selection_success_and_legacy_codex_without_agent_has_no_new_gate():
    async def exercise():
        session = SessionView(
            id="s",
            connectorId="c",
            connectorStatus="online",
            runtime="opencode",
            runtimeId="rti_work",
            externalSessionId="native",
            status="idle",
            takeover=True,
            updatedSeq=1,
        )
        calls = []

        async def get_session(*args, **kwargs):
            return session

        async def online(*args):
            return True

        async def activate(*args, **kwargs):
            calls.append(("activate", kwargs))

        async def request(connector_id, method, params, **kwargs):
            calls.append((method, copy.deepcopy(params)))
            if method == "session.capabilities":
                return {
                    "capabilitySet": {
                        "revision": 1,
                        "capabilities": [
                            {
                                "capabilityId": "catalog.agent"
                                if session.runtime == "opencode"
                                else "catalog.model",
                                "scope": "runtime",
                                "runtime": session.runtime,
                                "runtimeId": "rti_work",
                                "supported": True,
                                "available": True,
                                "allowed": True,
                            }
                        ],
                    }
                }
            return {
                "state": {
                    "sessionId": "s",
                    "runtime": session.runtime,
                    "runtimeId": "rti_work",
                    "status": "idle",
                    **(
                        {"externalSessionId": session.externalSessionId}
                        if session.runtime == "opencode"
                        else {}
                    ),
                    "selections": params["selections"],
                }
            }

        service = SessionRunService(
            SimpleNamespace(get_session=get_session),
            SimpleNamespace(is_online=online, request=request),
            SimpleNamespace(ensure_session_routable=activate),
        )
        state, _ = await service.update_session_selections(
            "s",
            SessionSelectionPatchRequest(selections={"agent": "plan"}),
            user_id="owner",
        )
        assert state.selections["agent"] == "plan"
        assert [method for method, _ in calls] == [
            "session.capabilities",
            "activate",
            "session.selections.update",
        ]
        assert calls[-1][1]["externalSessionId"] == "native"
        session.runtime = "codex"
        calls.clear()
        await service.update_session_selections(
            "s",
            SessionSelectionPatchRequest(selections={"model": "gpt"}),
            user_id="owner",
        )
        assert [method for method, _ in calls] == [
            "session.capabilities",
            "activate",
            "session.selections.update",
        ]

    asyncio.run(exercise())
