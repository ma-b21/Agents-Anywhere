"""Last-prompt edits are native, fenced by item identity, never text equality."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from test_codex_runtime import FakeCodexClient, FakeHost, _config
from test_opencode_control import Native, create, rig

from connector.runtime_protocol import (
    RuntimeAttachment,
    RuntimeConflictError,
    RuntimeInvalidRequestError,
)
from connector.runtimes.codex.runtime import CodexRuntime
from connector.runtimes.codex.sdk.runtime_client import (
    CodexThreadTurnsPage,
    CodexThreadTurnsResult,
)
from connector.runtimes.opencode.timeline import message_item_id
from connector.server.runtime_turn_rpc import dispatch_session_edit_last


def user(mid="u", text="typo"):
    return {
        "id": mid,
        "type": "userMessage",
        "content": [{"type": "text", "text": text}],
    }


class Codex(FakeCodexClient):
    def __init__(self):
        super().__init__()
        self.history = [
            {"id": "a", "status": "completed", "items": [user("u0", "keep")]},
            {
                "id": "b",
                "status": "completed",
                "items": [
                    user(),
                    {"id": "r", "type": "agentMessage", "text": "old reply"},
                ],
            },
        ]
        self.reverted = []

    async def list_thread_turns_page(self, thread_id, cursor=None, limit=20):
        assert thread_id == "thread_1" and limit == 1
        return CodexThreadTurnsPage(tuple(self.history[-1:]))

    async def list_thread_turns(self, thread_id):
        return CodexThreadTurnsResult(tuple(self.history))

    async def resume_for_edit(self, thread_id):
        assert thread_id == "thread_1"

    async def revert_thread(self, thread_id, turn_id):
        assert self.history[-1]["id"] == turn_id
        self.reverted.append((thread_id, turn_id))
        self.history.pop()


async def codex():
    client = Codex()
    host = FakeHost()
    runtime = CodexRuntime(config=_config(), host=host, client=client)
    snapshot = await runtime.get_session_snapshot("sess_1", "thread_1")
    target = [i.id for i in snapshot.items if i.role == "user"][-1]
    return (
        runtime,
        client,
        host,
        {
            "sessionId": "sess_1",
            "externalSessionId": "thread_1",
            "targetItemId": target,
            "content": "corrected",
            "clientMessageId": "client-2",
        },
    )


@pytest.mark.parametrize("first", [False, True])
def test_codex_edit_replaces_only_tail_and_syncs_before_resend(first):
    async def run():
        runtime, client, host, args = await codex()
        if first:
            client.history.pop(0)
        result = await dispatch_session_edit_last(runtime, args, stop_only=False)
        assert result.get("ok", True)
        assert client.reverted == [("thread_1", "b")]
        assert host.timeline_syncs[-1]["complete"]
        assert [i.content["text"] for i in host.timeline_syncs[-1]["items"]] == (
            [] if first else ["keep"]
        )
        assert client.requests[-1][0] == "turn/start"
        assert client.requests[-1][1]["input"][0]["text"] == "corrected"
        with pytest.raises(RuntimeConflictError):
            await dispatch_session_edit_last(runtime, args, stop_only=False)
        assert len(client.reverted) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    ["superseded", "steer", "busy", "missing", "reply", "attachment", "native_image"],
)
def test_codex_edit_rejects_uncertain_head_and_missing_media(kind):
    async def run():
        runtime, client, host, args = await codex()
        if kind == "superseded":
            client.history.append(
                {"id": "new", "status": "completed", "items": [user("fresh")]}
            )
        if kind == "steer":
            client.history[-1]["items"].append(user("u2"))
        if kind == "busy":
            client.history[-1]["status"] = "inProgress"
        if kind == "missing":
            args["targetItemId"] = ""
        if kind == "reply":
            client.history[-1]["items"] = [{"type": "steeringUserMessage", "id": "u"}]
        if kind == "native_image":
            client.history[-1]["items"][0]["content"].append(
                {"type": "image", "url": "data:image/png;base64,AA=="}
            )
        if kind == "attachment":

            async def missing(*_):
                raise RuntimeError("attachment not found")

            host.attachment_download = missing
        with pytest.raises((RuntimeConflictError, RuntimeInvalidRequestError)):
            if kind == "attachment":
                await runtime.edit_last_message(
                    "sess_1",
                    "thread_1",
                    args["targetItemId"],
                    content="new",
                    client_message_id="new",
                    attachments=(
                        RuntimeAttachment(
                            file_id="lost", name="lost.png", media_type="image/png"
                        ),
                    ),
                )
            else:
                await dispatch_session_edit_last(runtime, args, stop_only=False)
        assert not client.reverted
        assert not any(r[0] == "turn/start" for r in client.requests)

    asyncio.run(run())


def test_codex_stop_does_not_revert_and_checks_actual_running_turn():
    async def run():
        runtime, client, _host, args = await codex()
        runtime._active_turn_ids["sess_1"] = "newer"
        with pytest.raises(RuntimeConflictError):
            await dispatch_session_edit_last(runtime, args, stop_only=True)
        runtime._active_turn_ids["sess_1"] = "b"
        await runtime._session_states.update(
            session_id="sess_1", external_session_id="thread_1", status="running"
        )
        result = await dispatch_session_edit_last(runtime, args, stop_only=True)
        assert result["interrupted"] and not client.reverted
        assert len(client.history) == 2

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["sync", "start"])
def test_codex_partial_failure_is_explicit_and_never_reverts_twice(failure):
    async def run():
        runtime, client, host, args = await codex()

        async def fail(*_args, **_kwargs):
            raise TimeoutError("lost reply")

        if failure == "sync":
            host.timeline_sync = fail
        else:
            client.start_turn = fail
        result = await dispatch_session_edit_last(runtime, args, stop_only=False)
        assert result["ok"] is False and result["reverted"] is True
        assert result["code"] == "codex_edit_reverted"
        assert len(client.history) == 1 and client.history[0]["id"] == "a"
        with pytest.raises(RuntimeConflictError):
            await dispatch_session_edit_last(runtime, args, stop_only=False)
        assert client.reverted == [("thread_1", "b")]

    asyncio.run(run())


def test_codex_parallel_edits_are_serialized_and_thread_bound():
    async def run():
        runtime, client, _host, args = await codex()
        await runtime._session_states.update(
            session_id="sess_1", external_session_id="wrong", status="idle"
        )
        with pytest.raises(RuntimeConflictError):
            await dispatch_session_edit_last(runtime, args, stop_only=False)
        await runtime._session_states.update(
            session_id="sess_1", external_session_id="thread_1", status="idle"
        )
        original = client.revert_thread

        async def delay(thread, turn):
            await asyncio.sleep(0.03)
            await original(thread, turn)

        client.revert_thread = delay
        results = await asyncio.gather(
            dispatch_session_edit_last(runtime, args, stop_only=False),
            dispatch_session_edit_last(
                runtime, {**args, "clientMessageId": "other"}, stop_only=False
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(r, RuntimeConflictError) for r in results) == 1
        assert sum(isinstance(r, dict) for r in results) == 1
        assert client.reverted == [("thread_1", "b")]

    asyncio.run(run())


class EditingNative(Native):
    async def handle(self, request):
        path = request.url.path
        if path.endswith("/revert/stage"):
            import json

            body = json.loads(request.content)
            self.writes.append((path, body, {}))
            assert body["files"] is False
            staged = {"messageID": body["messageID"], "files": [], "snapshot": "s"}
            self.sessions[path.split("/")[3]]["revert"] = staged
            if self.mode == "new-input":
                self.messages["msg_external"] = {"type": "user", "id": "msg_external"}
            if self.mode == "stage-timeout":
                raise httpx.ReadTimeout("lost stage response")
            return httpx.Response(200, json={"data": staged})
        if request.method == "DELETE":
            assert path.endswith("/revert")
            self.writes.append((path, None, {}))
            self.sessions[path.split("/")[3]].pop("revert")
            return httpx.Response(204)
        return await super().handle(request)


@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "reject",
        "stale",
        "different",
        "pending",
        "existing",
        "timeout",
        "steer",
        "stop",
        "new-input",
        "stage-timeout",
    ],
)
def test_opencode_edit_queue_only_never_restores_files(tmp_path, mode):
    async def run():
        c, n, _ = await rig(tmp_path, EditingNative())
        try:
            first = (await create(c, tmp_path)).result
            native = first["externalSessionId"]
            msg = first["nativeMessageId"]
            n.messages[msg] = n.inboxes[native].pop()
            if mode == "steer":
                n.running = True
                n.sessions[native]["time"]["busy"] = 4
                result = await c.send(
                    "aa", native, "steer", client_message_id="s", delivery="steer"
                )
                msg = result.result["nativeMessageId"]
                n.messages[msg] = n.inboxes[native].pop()
                n.running = False
                n.sessions[native]["time"]["idle"] = 5
            target = message_item_id("aa", msg, "message", 0)
            if mode == "pending":
                n.inboxes[native].append(n.messages[msg])
            if mode == "existing":
                n.sessions[native]["revert"] = {
                    "messageID": msg,
                    "files": [{"file": "other"}],
                }
            if mode == "different":
                n.messages["msg_external"] = {"type": "user", "id": "msg_external"}
            if mode == "stale":
                target = "wrong"
            n.writes.clear()
            n.mode = mode
            if mode == "stop":
                n.running = True
                n.sessions[native]["time"]["busy"] = 4
                await c.interrupt("aa", target_item_id=target, expected_native=native)
                assert len(n.writes) == 1 and n.writes[0][0].endswith("/interrupt")
                return

            async def send():
                return await c.send(
                    "aa",
                    native,
                    "corrected",
                    client_message_id="client2",
                    target_item_id=target,
                )

            if mode in {"pending", "different", "stale", "existing", "steer"}:
                with pytest.raises(RuntimeConflictError):
                    await send()
                assert not n.writes
                return
            if mode == "new-input":
                with pytest.raises(RuntimeConflictError):
                    await send()
                assert len(n.writes) == 1 and "revert" in n.sessions[native]
                return
            if mode == "stage-timeout":
                result = await send()
                assert not result.ok and result.result["deliveryStatus"] == "unknown"
                with pytest.raises(RuntimeConflictError):
                    await c.send("aa", native, "next", client_message_id="client3")
                assert len(n.writes) == 1 and "revert" in n.sessions[native]
                return
            result = await send()
            assert n.writes[0][1] == {"messageID": msg, "files": False}
            assert n.writes[1][0].endswith("/prompt")
            assert n.writes[1][1]["text"] == "corrected"
            if mode == "reject":
                assert not result.ok and "revert" not in n.sessions[native]
                assert n.writes[-1][0].endswith("/revert")
            else:
                assert result.ok == (mode == "ok")
                await send()
                assert len(n.writes) == 2
        finally:
            await c.client.aclose()

    asyncio.run(run())
