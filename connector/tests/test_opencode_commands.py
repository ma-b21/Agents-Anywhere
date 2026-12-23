from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_opencode_control import Native, create, rig

from connector.runtime_protocol import (
    RuntimeCommandResult,
    RuntimeConflictError,
    RuntimeInvalidRequestError,
)
from connector.runtimes.opencode.commands import execute_command, list_commands
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.server.runtime_turn_rpc import dispatch_session_command_execute


class Commands(Native):
    def __init__(self):
        super().__init__()
        self.config = {
            "summary": {"template": "Summarize: $ARGUMENTS", "description": "Summary"},
            "plain": {"template": "Say hello"},
            "goal": {"template": "Reserved"},
            "share": {"template": "Reserved"},
            "script": {"template": "!" + chr(96) + "synthetic" + chr(96)},
            "other-agent": {"template": "Say hello", "agent": "other"},
            "identity": {"template": "@fixture"},
        }
        self.requests = []
        self.action = "success"

    async def handle(self, request):
        path = request.url.path
        if path in ("/api/command", "/api/config"):
            assert request.method == "GET"
            cwd = request.url.params["location[directory]"]
            self.requests.append((path, cwd))
            if path == "/api/config":
                if self.action == "no-config":
                    return httpx.Response(404)
                return httpx.Response(
                    200,
                    json=[
                        {
                            "type": "document",
                            "info": {
                                "commands": self.config,
                                "providers": {"private": "synthetic-secret"},
                            },
                        }
                    ],
                )
            rows = [
                {"name": name, "description": fields.get("description")}
                for name, fields in self.config.items()
            ]
            if self.action == "duplicate":
                rows.append(rows[0])
            return httpx.Response(
                200,
                json={
                    "location": {
                        "directory": "wrong" if self.action == "wrong" else cwd
                    },
                    "data": [{"name": "unverified"}, *rows],
                },
            )
        if request.method == "POST" and path.endswith(("/command", "/compact")):
            native = path.split("/")[3]
            body = json.loads(request.content)
            self.writes.append((path, body, {}))
            if self.action == "reject":
                return httpx.Response(400, json={"detail": "synthetic-secret"})
            if self.action == "timeout":
                raise httpx.ReadTimeout("synthetic-secret")
            self.sessions[native]["time"].update(busy=10, idle=12, updated=11)
            if path.endswith("/compact"):
                msg = body["id"]
                self.messages[msg] = {
                    "type": "compaction",
                    "id": msg,
                    "time": {"created": 11},
                    "status": "running",
                }
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "type": "compaction",
                            "id": msg,
                            "sessionID": native
                            if self.action != "mismatch"
                            else "ses_other",
                            "delivery": "queue",
                            "time": {"created": 10},
                            "payload": {},
                        }
                    },
                )
            text = (
                self.config[body["name"]]["template"]
                .replace("$ARGUMENTS", body["text"])
                .strip()
            )
            self.messages["msg_command"] = {
                "type": "user",
                "id": "msg_command",
                "time": {"created": 11},
                "text": text if self.action != "mismatch" else "external",
            }
            if self.action == "race":
                self.messages["msg_tui"] = {
                    "type": "user",
                    "id": "msg_tui",
                    "time": {"created": 11},
                    "text": text,
                }
            return httpx.Response(204)
        return await super().handle(request)


async def ready(tmp_path):
    c, n, _ = await rig(tmp_path, Commands())
    first = await create(c, tmp_path)
    msg = first.result["nativeMessageId"]
    n.inboxes.clear()
    n.messages[msg] = {
        "id": msg,
        "type": "user",
        "time": {"created": 3},
        "text": "hello",
    }
    key = first.result["externalSessionId"]
    n.sessions[key]["time"].update(busy=3, idle=5, updated=4)
    n.writes.clear()
    return c, n, key


def test_command_catalog_is_scoped_redacted_and_reloadable(tmp_path):
    async def run():
        c, n, key = await ready(tmp_path)
        async with c.client:
            entries = await list_commands(c, "aa", key, None, 100)
            assert {item.id for item in entries if item.enabled} == {
                "summary",
                "plain",
                "compact",
            }
            assert n.requests == [
                ("/api/command", str(tmp_path)),
                ("/api/config", str(tmp_path)),
            ]
            assert "synthetic-secret" not in repr(entries) and "$ARGUMENTS" not in repr(
                entries
            )
            assert all(item.disabled_reason for item in entries if not item.enabled)
            for mode in ("duplicate", "no-config"):
                n.action = mode
                (entry,) = await list_commands(c, "aa", key, "summary", 1)
                assert not entry.enabled
            n.action = "wrong"
            with pytest.raises(OpenCodeProtocolError):
                await list_commands(c, "aa", key, None, 50)
            assert not n.writes

    asyncio.run(run())


@pytest.mark.parametrize(
    "command,raw,args",
    [
        ("co", "/co", ()),
        ("goal", "/goal", ()),
        ("share", "/share", ()),
        ("unverified", "/unverified", ()),
        ("script", "/script", ()),
        ("other-agent", "/other-agent", ()),
        ("identity", "/identity", ()),
        ("plain", "/plain arg", ("arg",)),
        ("compact", "/compact arg", ("arg",)),
        ("summary", "/summary x", ("y",)),
        ("summary", "/summary\nmore", ("more",)),
        ("summary", "/summary @file", ("@file",)),
        ("summary", None, ("a" * 4097,)),
    ],
)
def test_unapproved_commands_never_become_prompts(tmp_path, command, raw, args):
    async def run():
        c, n, key = await ready(tmp_path)
        async with c.client:
            with pytest.raises(RuntimeInvalidRequestError):
                await execute_command(c, "aa", key, command, raw, args, "cmd-id")
            with pytest.raises(RuntimeInvalidRequestError):
                await c.send("aa", key, raw or "/summary", client_message_id="m")
            assert not n.writes

    asyncio.run(run())


@pytest.mark.parametrize("command", ["summary", "compact"])
def test_live_confirmation_and_reconnect_have_one_native_post(tmp_path, command):
    async def run():
        c, n, key = await ready(tmp_path)
        raw, args = (
            ("/summary two  words", ("two", "words"))
            if command == "summary"
            else ("/compact", ())
        )

        async def execute():
            return await execute_command(c, "aa", key, command, raw, args, "cmd_id")

        async with c.client:
            results = await asyncio.gather(execute(), execute())
            assert all(r.ok for r in results)
            assert len(n.writes) == 1
            path, body, _ = n.writes[0]
            if command == "summary":
                assert path.endswith("/command") and body == {
                    "name": "summary",
                    "text": "two  words",
                    "delivery": "queue",
                }
            else:
                assert (
                    path.endswith("/compact")
                    and body["id"].startswith("msg_")
                    and "text" not in body
                )
        c, _, _ = await rig(tmp_path, n)
        async with c.client:
            assert (await execute()).ok
            assert len(n.writes) == 1
            with pytest.raises(RuntimeConflictError):
                await execute_command(c, "aa", key, "plain", "/plain", (), "cmd_id")
            assert (
                await c.send(
                    "aa", key, "/home/me/file explain", client_message_id="after"
                )
            ).ok
            assert len(n.writes) == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "command,mode",
    [
        ("summary", "timeout"),
        ("summary", "race"),
        ("summary", "mismatch"),
        ("compact", "mismatch"),
        ("compact", "timeout"),
        ("summary", "reject"),
        ("compact", "reject"),
    ],
)
def test_uncertain_malformed_or_rejected_callback_never_replays(
    tmp_path, command, mode
):
    async def run():
        c, n, key = await ready(tmp_path)
        async with c.client:
            n.action = mode
            for _ in range(2):
                result = await execute_command(
                    c, "aa", key, command, "/" + command, (), "retry"
                )
                assert not result.ok and "synthetic-secret" not in repr(result)
                assert result.result["deliveryStatus"] == (
                    "rejected" if mode == "reject" else "unknown"
                )
            assert len(n.writes) == 1
            if mode in ("race", "mismatch"):
                with pytest.raises(RuntimeConflictError):
                    await c.send("aa", key, "continue", client_message_id="new")
                assert c.store.binding(c.source.generation, key)["frozen"]

    asyncio.run(run())


def test_project_command_change_running_and_released_takeover_block_execution(tmp_path):
    async def run():
        c, n, key = await ready(tmp_path)
        async with c.client:
            assert (await list_commands(c, "aa", key, "summary", 1))[0].enabled
            n.config["summary"]["template"] = "@file"
            with pytest.raises(RuntimeInvalidRequestError):
                await execute_command(c, "aa", key, "summary", "/summary", (), "cmd")
            n.running = True
            with pytest.raises(RuntimeConflictError):
                await execute_command(c, "aa", key, "compact", "/compact", (), "cmd")
            await c.takeover("aa", key, False)
            with pytest.raises(RuntimeConflictError):
                await execute_command(c, "aa", key, "compact", "/compact", (), "cmd")
            assert not n.writes

    asyncio.run(run())


def test_rpc_preserves_command_id_only_when_supplied():
    runtime = SimpleNamespace(
        execute_command=AsyncMock(return_value=RuntimeCommandResult("compact"))
    )
    params = {
        "sessionId": "aa",
        "command": "compact",
        "externalSessionId": "ses_native",
        "raw": "/compact",
    }
    asyncio.run(dispatch_session_command_execute(runtime, params))
    assert "client_command_id" not in runtime.execute_command.await_args.kwargs
    asyncio.run(
        dispatch_session_command_execute(
            runtime, {**params, "clientCommandId": "cmd_1"}
        )
    )
    assert runtime.execute_command.await_args.kwargs["client_command_id"] == "cmd_1"
    for invalid in (False, "", "a" * 129, ["cmd"]):
        with pytest.raises(ValueError, match="clientCommandId"):
            asyncio.run(
                dispatch_session_command_execute(
                    runtime, {**params, "clientCommandId": invalid}
                )
            )
    assert runtime.execute_command.await_count == 2
