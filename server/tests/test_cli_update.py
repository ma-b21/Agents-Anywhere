from __future__ import annotations

import pytest
from test_agent_catalog import AUTH, make_client

PATH = "/connectors/conn_owned/runtimes/rti_work/cli-update"
SCOPE = {"runtime": "codex", "runtimeId": "rti_work"}
OFFER = {"state": "available", "currentVersion": "0.180.0", "version": "0.190.0"}


def test_read_does_not_approve_update_and_click_is_scoped():
    client, rpc = make_client("codex")
    rpc.override = {**SCOPE, "update": OFFER}
    assert client.get(PATH, headers=AUTH).json() == OFFER
    assert rpc.calls == [("conn_owned", "runtime.cliUpdateStatus", SCOPE)]
    rpc.override["update"] = {**OFFER, "state": "installing"}
    result = client.post(PATH, headers=AUTH, json={"version": OFFER["version"]})
    assert result.json()["state"] == "installing"
    assert rpc.calls[-1] == (
        "conn_owned",
        "runtime.cliUpdateInstall",
        {**SCOPE, "version": "0.190.0"},
    )
    assert (
        client.post(PATH, headers=AUTH, json={"version": "0.189.0"}).status_code == 409
    )


def test_requires_ownership_and_exact_stable_version():
    client, rpc = make_client("codex")
    approval = {"version": "0.190.0"}
    assert client.post(PATH, json=approval).status_code == 401
    for key in ("conn_owned", "rti_work"):
        assert (
            client.post(
                PATH.replace(key, "other"), json=approval, headers=AUTH
            ).status_code
            == 404
        )
    for payload in (
        {},
        {"version": "latest"},
        {"version": "0.1.1a1"},
        {**approval, "url": "elsewhere"},
    ):
        assert client.post(PATH, headers=AUTH, json=payload).status_code == 422
    assert not rpc.calls
    other, other_rpc = make_client("opencode")
    assert other.post(PATH, headers=AUTH, json=approval).status_code == 409
    assert not other_rpc.calls


@pytest.mark.parametrize(
    "invalid",
    [
        {"runtimeId": "other"},
        {"runtime": "other"},
        {"update": {"state": "available"}},
        {"update": {**OFFER, "version": "0.0.1"}},
        {"update": {**OFFER, "extra": "detail"}},
    ],
)
def test_validates_connector_status(invalid):
    client, rpc = make_client("codex")
    rpc.override = {**SCOPE, "update": OFFER, **invalid}
    assert client.get(PATH, headers=AUTH).status_code == 502


def test_status_only_reads_running_instances():
    from types import SimpleNamespace

    from agent_server.deps import get_device_runtime_service

    client, rpc = make_client("codex")

    async def stopped(*args, **kwargs):
        return SimpleNamespace(
            runtimeType="codex", runtimeId="rti_work", active=True, status="error"
        )

    client.app.dependency_overrides[get_device_runtime_service] = lambda: (
        SimpleNamespace(get_runtime=stopped)
    )
    assert client.get(PATH, headers=AUTH).status_code == 409
    assert (
        client.post(PATH, headers=AUTH, json={"version": "0.190.0"}).status_code == 409
    )
    assert not rpc.calls
