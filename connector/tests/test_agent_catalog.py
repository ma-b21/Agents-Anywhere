from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from connector.runtime_protocol import (
    AgentRuntime,
    RuntimeAgentCatalog,
    RuntimeAgentItem,
    RuntimeCatalogContext,
    RuntimeIdentity,
    RuntimeInstance,
    RuntimeInstanceSpec,
    RuntimeInvalidRequestError,
    RuntimeModelCatalog,
    RuntimeModelItem,
    RuntimeUnsupportedError,
)
from connector.server.protocol import ProtocolModelCatalog as LegacyModelCatalog
from connector.server.runtime_rpc import RuntimeRpcHandler
from connector.server.runtime_rpc_params import RuntimeContextCatalogParams


class LegacyRuntime(AgentRuntime):
    @property
    def identity(self):
        return RuntimeIdentity(runtime="codex", runtime_version="test")

    async def list_model_catalog(self, query=None, limit=100):
        # Deliberately keep the old signature: no cwd/refresh keywords.
        return RuntimeModelCatalog(
            "codex", 1, (RuntimeModelItem("model", query or "Model"),)
        )


class ContextRuntime(LegacyRuntime):
    @property
    def identity(self):
        return RuntimeIdentity(runtime="opencode", runtime_version="test")

    def __init__(self):
        self.calls = []

    async def list_agent_catalog(
        self, context=None, query=None, limit=100, refresh=False
    ):
        self.calls.append((context, query, limit, refresh))
        return RuntimeAgentCatalog(
            "opencode",
            3,
            (RuntimeAgentItem("plan", "Plan", "plan"),),
            context=context,
        )

    async def list_model_catalog_for_context(
        self, context, query=None, limit=100, refresh=False
    ):
        self.calls.append((context, query, limit, refresh))
        return RuntimeModelCatalog("opencode", 4, (), context=context)


def handler(native):
    bound = RuntimeInstance(
        RuntimeInstanceSpec("rti_work", native.identity.runtime, "Work"), native
    )
    supervisor = SimpleNamespace(resolve_runtime=lambda runtime_id, runtime_type: bound)
    return RuntimeRpcHandler(supervisor, SimpleNamespace())


def test_agent_rpc_preserves_context_and_binds_instance_without_permission_alias():
    native = ContextRuntime()
    rpc = handler(native)
    result = asyncio.run(
        rpc.dispatch(
            "runtime.agentCatalog",
            {
                "runtime": "opencode",
                "runtimeId": "rti_work",
                "cwd": "D:/项目 A",
                "sessionId": "aa_session",
                "externalSessionId": "ses_native",
                "query": "pl",
                "limit": 10,
                "refresh": True,
            },
        )
    )
    assert result["runtimeId"] == result["catalog"]["runtimeId"] == "rti_work"
    assert result["catalog"]["runtime"] == "opencode"
    assert result["catalog"]["context"] == {
        "cwd": "D:/项目 A",
        "sessionId": "aa_session",
    }
    assert result["catalog"]["agents"][0]["selectionId"] == "plan"
    assert "permissions" not in result["catalog"]
    assert "externalSessionId" not in result["catalog"]["context"]
    assert native.calls == [
        (RuntimeCatalogContext("D:/项目 A", "aa_session", "ses_native"), "pl", 10, True)
    ]


def test_context_model_requests_do_not_share_cwd_and_default_agent_is_unsupported():
    native = ContextRuntime()
    rpc = handler(native)
    for cwd in ("/project-a", "/project-b"):
        result = asyncio.run(
            rpc.dispatch(
                "runtime.modelCatalog",
                {
                    "runtime": "opencode",
                    "runtimeId": "rti_work",
                    "cwd": cwd,
                },
            )
        )
        assert result["catalog"]["context"]["cwd"] == cwd
    assert [call[0].cwd for call in native.calls] == ["/project-a", "/project-b"]
    with pytest.raises(RuntimeUnsupportedError, match="list_agent_catalog"):
        asyncio.run(LegacyRuntime().list_agent_catalog())


def test_legacy_model_signature_and_wire_shape_remain_compatible():
    rpc = handler(LegacyRuntime())
    for extra in ({}, {"cwd": "/repo", "refresh": True}):
        result = asyncio.run(
            rpc.dispatch(
                "runtime.modelCatalog",
                {
                    "runtime": "codex",
                    "runtimeId": "rti_work",
                    "query": "GPT",
                    **extra,
                },
            )
        )
        assert result["catalog"]["models"][0]["displayName"] == "GPT"
        assert "context" not in result["catalog"]


def test_legacy_connector_parser_accepts_context_as_an_ignored_extension():
    payload = {
        "runtime": "opencode",
        "runtimeId": "rti_work",
        "revision": 1,
        "models": [],
        "context": {"cwd": "/project", "sessionId": "aa_session"},
    }
    legacy = LegacyModelCatalog.model_validate(payload)
    assert legacy.model_dump(mode="json") == {
        "runtime": "opencode", "revision": 1, "models": [],
    }


@pytest.mark.parametrize(
    "extra",
    [
        {"limit": 0},
        {"limit": 201},
        {"limit": True},
        {"limit": "10"},
        {"refresh": "false"},
        {"cwd": ""},
        {"cwd": "bad\x00path"},
        {"query": "x" * 513},
        {"sessionId": []},
        {"externalSessionId": "native"},
        {"unknown": "value"},
    ],
)
def test_context_catalog_rejects_malformed_or_unbounded_parameters(extra):
    with pytest.raises(RuntimeInvalidRequestError):
        RuntimeContextCatalogParams.parse(
            {"runtime": "opencode", "runtimeId": "rti_work", **extra}
        )
