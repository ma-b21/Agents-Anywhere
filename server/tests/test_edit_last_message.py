from __future__ import annotations

import asyncio

import pytest
from test_backend_mvp import FakeLocalRpc, create_connector_and_session, make_client


class EditRpc(FakeLocalRpc):
    enabled = True
    fault = None

    async def request(self, connector_id, method, params, *, timeout=30):
        if method in {"session.edit_last", "session.interrupt_for_edit"}:
            self.requests.append((connector_id, method, params, timeout))
            if self.fault == "timeout":
                raise TimeoutError()
            if self.fault == "reverted":
                return {
                    "ok": False,
                    "code": "codex_edit_reverted",
                    "message": "already reverted",
                }
            return (
                {"interrupted": True}
                if method == "session.interrupt_for_edit"
                else {"externalSessionId": params["externalSessionId"]}
            )
        result = await super().request(connector_id, method, params, timeout=timeout)
        if method == "session.capabilities" and self.enabled:
            for item in result["capabilitySet"]["capabilities"]:
                if item["capabilityId"] == "session.send_message":
                    item["metadata"] = {"editLastMessage": True}
        return result


def setup_client(tmp_path):
    client = make_client(tmp_path)
    cid, _, sid, headers = create_connector_and_session(client)
    rpc = EditRpc()
    client.app.state.rpc = rpc
    asyncio.run(client.app.state.store.set_connector_status(cid, "online"))
    return client, rpc, cid, sid, headers


@pytest.mark.parametrize(
    "mode", ["resend", "stop", "old", "read-only", "busy", "lost-file"]
)
def test_last_message_edit_is_a_distinct_scoped_session_operation(tmp_path, mode):
    client, rpc, cid, sid, headers = setup_client(tmp_path)
    if mode != "read-only":
        client.post(f"/sessions/{sid}/takeover", headers=headers).raise_for_status()
    if mode in {"stop", "busy"}:
        rpc.runtime_states[sid] = {
            "runtime": "codex",
            "sessionId": sid,
            "status": "running",
            "selections": {},
            "metadata": {},
        }
    rpc.enabled = mode != "old"
    body = {
        "action": "resend",
        "targetItemId": "aa-last",
        "content": "fixed",
        "clientMessageId": "new-id",
    }
    if mode == "stop":
        body = {"action": "stop", "targetItemId": "aa-last"}
    if mode == "lost-file":
        body["attachments"] = [{"fileId": "file_does_not_exist"}]
    response = client.post(
        f"/sessions/{sid}/runtime/messages/edit-last", headers=headers, json=body
    )
    ops = [
        (m, p)
        for _, m, p, _ in rpc.requests
        if m
        in {
            "session.edit_last",
            "session.interrupt_for_edit",
            "session.send_message",
            "session.interrupt",
            "session.steer",
        }
    ]
    if mode not in {"resend", "stop"}:
        assert response.status_code in {404, 409}, response.text
        assert ops == []
        return
    assert response.status_code == 200, response.text
    assert len(ops) == 1
    method, params = ops[0]
    assert method == (
        "session.edit_last" if mode == "resend" else "session.interrupt_for_edit"
    )
    assert params["targetItemId"] == "aa-last"
    assert params["externalSessionId"] == f"thr_{cid}_demo"
    if mode == "resend":
        assert params["content"] == "fixed" and params["clientMessageId"] == "new-id"
    else:
        assert "content" not in params


@pytest.mark.parametrize("fault", ["timeout", "reverted"])
def test_failed_edit_does_not_leave_an_active_run_or_append(tmp_path, fault):
    client, rpc, _, sid, headers = setup_client(tmp_path)
    client.post(f"/sessions/{sid}/takeover", headers=headers).raise_for_status()
    rpc.fault = fault
    body = {
        "action": "resend",
        "targetItemId": "last",
        "content": "fixed",
        "clientMessageId": "new",
    }
    response = client.post(
        f"/sessions/{sid}/runtime/messages/edit-last", headers=headers, json=body
    )
    assert response.status_code == (504 if fault == "timeout" else 409), response.text
    if fault == "reverted":
        assert response.json()["detail"]["code"] == "codex_edit_reverted"
    assert asyncio.run(client.app.state.store.get_active_run(sid)) is None
    assert [
        m
        for _, m, _, _ in rpc.requests
        if m in {"session.edit_last", "session.send_message"}
    ] == ["session.edit_last"]


def test_edit_never_degrades_to_a_plain_send(tmp_path):
    client, rpc, _, sid, headers = setup_client(tmp_path)
    url = f"/sessions/{sid}/runtime/messages"
    for endpoint, body in [
        ("", {"content": "x", "targetItemId": "id"}),
        ("/edit-last", {"action": "stop", "targetItemId": "id", "content": "x"}),
        ("/edit-last", {"action": "resend", "content": "x", "clientMessageId": "id"}),
        ("/edit-last", {"action": "resend", "content": "x", "targetItemId": "id"}),
        (
            "/edit-last",
            {
                "action": "resend",
                "content": "x",
                "targetItemId": "id",
                "clientMessageId": "new",
                "files": True,
            },
        ),
    ]:
        assert (
            client.post(url + endpoint, headers=headers, json=body).status_code == 422
        )
    assert not any(
        m in {"session.edit_last", "session.send_message", "session.interrupt_for_edit"}
        for _, m, _, _ in rpc.requests
    )
