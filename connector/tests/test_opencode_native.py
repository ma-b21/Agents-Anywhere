"""Opt-in, isolated native service tests. Supply AA_TEST_OPENCODE_CLI explicitly.

Only the loopback provider below is enabled. Never inherit a provider secret,
an existing registration, an OpenCode DB or a project from the parent process.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_notice_delivery import receipt

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import (
    RuntimeAttachment,
    RuntimeCatalogContext,
    RuntimeConflictError,
    RuntimeInstanceSpec,
)
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.discovery import read_registration, registration_path
from connector.runtimes.opencode.errors import OpenCodeTransportError
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.provider import OpenCodeProvider
from connector.runtimes.opencode.service import OpenCodeServiceLauncher
from connector.server.runtime_host import ConnectorRuntimeHost

pytestmark = pytest.mark.skipif(
    not os.environ.get("AA_TEST_OPENCODE_CLI"),
    reason="isolated native CLI test requires AA_TEST_OPENCODE_CLI",
)
AA = "opencode-" + "a" * 64
SELECTION = {"agent": "plan", "model": 'opencode-model:["aa-local","aa-test","fast"]'}


def isolated_environment(root, port):
    env = {
        key: os.environ[key]
        for key in (
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "PROCESSOR_ARCHITECTURE",
            "OS",
            "SystemDrive",
        )
        if key in os.environ
    }
    if sys.platform == "win32":
        system = Path(env["SYSTEMROOT"]) / "System32"
        env["PATH"] = os.pathsep.join(
            [str(system), str(system / "WindowsPowerShell/v1.0")]
        )
    else:
        env["PATH"] = os.defpath
    for key in (
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "OPENCODE_CONFIG_DIR",
    ):
        path = root / key
        path.mkdir()
        env[key] = str(path)
    env["HOME"] = env["USERPROFILE"]
    env["TMPDIR"] = env["TEMP"]
    for feature in (
        "AUTOUPDATE",
        "MODELS_FETCH",
        "DEFAULT_PLUGINS",
        "CLAUDE_CODE",
        "EXTERNAL_SKILLS",
        "PROJECT_CONFIG",
        "LSP_DOWNLOAD",
        "SHARE",
        "MCP",
        "WATCHER",
        "TERMINAL_TITLE",
    ):
        env["OPENCODE_DISABLE_" + feature] = "true"
    config = {
        "enabled_providers": ["aa-local"],
        "provider": {
            "aa-local": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "AA local",
                "options": {
                    "baseURL": f"http://127.0.0.1:{port}/v1",
                    "apiKey": "synthetic",
                },
                "models": {
                    "aa-test": {
                        "name": "AA test",
                        "attachment": True,
                        "modalities": {"input": ["text", "image"], "output": ["text"]},
                        "variants": {"fast": {"temperature": 0.1}},
                    }
                },
            }
        },
        "model": "aa-local/aa-test",
        "small_model": "aa-local/aa-test",
        "permission": {"read": "ask"},
        "command": {
            "aa-summary": {
                "template": "Summarize the following: $ARGUMENTS",
                "description": "Summarize test",
            }
        },
    }
    env.update(
        OPENCODE_DB=str(root / "data.sqlite"),
        OPENCODE_CONFIG_CONTENT=json.dumps(config),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        HTTP_PROXY="http://127.0.0.1:1",
        HTTPS_PROXY="http://127.0.0.1:1",
        NO_PROXY="127.0.0.1,localhost",
        AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES="1",
    )
    return env


class LocalModel:
    def __init__(self):
        self.messages = []
        self.reply = "AA local reply"
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.fail = False
        self.calls = 0
        self.tool = None

    def pause(self):
        self.entered.clear()
        self.release.clear()

    def handler(self):
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                with contextlib.suppress(ConnectionError):
                    self.respond()

            def respond(self):
                size = int(self.headers.get("Content-Length", "0"))
                if (
                    self.path != "/v1/chat/completions"
                    or not 0 < size < 4 * 1024 * 1024
                ):
                    return self.send_error(400)
                payload = json.loads(self.rfile.read(size))
                if payload.get("model") != "aa-test" or not payload.get("stream"):
                    return self.send_error(400)
                model.messages = payload.get("messages", [])
                model.calls += 1
                model.entered.set()
                if model.fail or not model.release.wait(timeout=25):
                    return self.send_error(400, "synthetic failure")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    ({"role": "assistant", "content": model.reply}, None),
                    ({}, "stop"),
                ]
                if model.tool:
                    name, args = model.tool
                    model.tool = None
                    call = {
                        "index": 0,
                        "id": "call_local_" + str(model.calls),
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    chunks = [
                        ({"role": "assistant", "tool_calls": [call]}, None),
                        ({}, "tool_calls"),
                    ]
                for delta, finish in chunks:
                    event = {
                        "id": "chatcmpl-local",
                        "model": "aa-test",
                        "object": "chat.completion.chunk",
                        "created": 1234567890,
                        "choices": [
                            {"index": 0, "delta": delta, "finish_reason": finish}
                        ],
                    }
                    self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        return Handler


class NativeHarness:
    def __init__(self, root, model, port):
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.cli = Path(os.environ["AA_TEST_OPENCODE_CLI"])
        assert self.cli.is_absolute() and self.cli.is_file()
        self.model = model
        self.env = isolated_environment(root, port)
        self.path = registration_path(environment=self.env)
        assert self.path.is_relative_to(root) and not self.path.exists()
        self.child = None
        self.sent = []
        self.writes = []
        self.lose_next_prompt = False
        self.runtime = None
        self.launcher = OpenCodeServiceLauncher(spawn=self.spawn)

    def spawn(self, binary, environment):
        assert self.child is None and binary.path.resolve() == self.cli.resolve()
        self.child = subprocess.Popen(
            binary.command(
                "serve", "--service", "--hostname", "127.0.0.1", "--port", "0"
            ),
            cwd=self.project,
            env=dict(environment),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        # Keep a real process handle for teardown. Only the short-lived
        # Windows launcher hand-off is simulated, not CLI discovery or HTTP.
        return self

    def poll(self):
        return 0 if self.child.poll() is None else self.child.returncode

    def client(self, endpoint):
        assert self.child and read_registration(self.path).pid == self.child.pid
        assert endpoint.password and endpoint.url.startswith("http://127.0.0.1:")
        harness = self

        class Client(OpenCodeClient):
            async def write_json(self, path, body, *, params=None):
                harness.writes.append(path)
                result = await super().write_json(path, body, params=params)
                if harness.lose_next_prompt and path.endswith("/prompt"):
                    harness.lose_next_prompt = False
                    raise OpenCodeTransportError("timeout")
                return result

        return Client(endpoint)

    async def attach(self, *, first=False):
        async def strict(items):
            self.sent.extend(items)
            return {"accepted": len(items), "rejected": []}

        async def deliver(items):
            return receipt(items)["results"]

        base = ConnectorRuntimeHost(
            "conn_local",
            AsyncMock(),
            AsyncMock(),
            strict_ingest_notifications=strict,
            notice_delivery=deliver,
        )
        base._runtime_kv = JsonKeyValueStore(self.root / "sync-kv.json")
        host = RuntimeInstanceHost(
            base, RuntimeInstanceSpec("rti_local", "opencode", "Test")
        )
        provider = OpenCodeProvider(
            environment=self.env,
            client_factory=self.client,
            service_launcher=self.launcher,
        )
        values = {"executablePath": str(self.cli)}

        async def make():
            config = await provider.validate_config(values)
            return await provider.create_runtime(
                replace(config, runtime_id="rti_local"), host
            )

        if self.runtime:
            await self.runtime.stop()
        if first:
            self.runtime = await make()
            with pytest.raises(SourceIdentityError) as caught:
                await self.runtime.start()
            assert caught.value.allowed_decisions == ("new",)
            values.update(
                sourceDecision="new", sourceConfirmation=caught.value.challenge_token
            )
        self.runtime = await make()
        await self.runtime.start()
        assert self.child.poll() is None
        return self.runtime

    async def wait_for(self, status, *, after=None):
        async with asyncio.timeout(20):
            while True:
                state = await self.runtime.get_session_state(AA, self.native)
                if state and state.status == status:
                    stamp = state.metadata["nativeStamp"]
                    if after is None or stamp.get("busy") != after:
                        return state
                await asyncio.sleep(0.05)

    async def send(self, text, **kwargs):
        return await self.runtime.start_turn(
            AA, self.native, text, client_message_id=text, **kwargs
        )


@contextlib.asynccontextmanager
async def isolated_service(tmp_path, *, attach=True):
    model = LocalModel()
    with ThreadingHTTPServer(("127.0.0.1", 0), model.handler()) as server:
        native = NativeHarness(tmp_path, model, server.server_port)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            if attach:
                await native.attach(first=True)
            yield native
        finally:
            model.release.set()
            try:
                if native.runtime:
                    await native.runtime.stop()
            finally:
                if native.child:
                    if native.child.poll() is None:
                        native.child.terminate()
                    native.child.wait(timeout=10)
                server.shutdown()
                worker.join(timeout=2)


def test_native_control_lifecycle(tmp_path):
    async def run():
        async with isolated_service(tmp_path) as h:
            runtime = h.runtime
            scope = RuntimeCatalogContext(cwd=str(h.project))
            agents = await runtime.list_agent_catalog(context=scope)
            assert {a.id for a in agents.agents} >= {"plan", "build"}
            assert not {"title", "general", "explore"}.intersection(
                a.id for a in agents.agents
            )
            models = await runtime.list_model_catalog_for_context(scope)
            assert SELECTION["model"] in [m.selection_id for m in models.models]
            assert "apiKey" not in repr(models)
            assert h.model.calls == 0 and not h.writes
            params = {
                "cwd": str(h.project),
                "title": "Synthetic",
                "client_message_id": "first",
                "selections": SELECTION,
            }
            first = await runtime.create_and_start_session(AA, "hello", **params)
            assert first.ok and first.result["accepted"]
            h.native = first.result["externalSessionId"]
            state = await h.wait_for("idle")
            assert (
                state.selections == SELECTION
                and state.status_reason == "opencode_execution_succeeded"
            )
            assert h.model.calls > 0
            original_writes = list(h.writes)
            retry = await runtime.create_and_start_session(
                AA, "hello", runtime_options={"reconcileOnly": True}, **params
            )
            assert (
                retry.ok
                and retry.result["nativeMessageId"] == first.result["nativeMessageId"]
            )
            assert h.writes == original_writes

            h.model.pause()
            assert (await h.send("hold", selections={"agent": "build"})).ok
            busy = await h.wait_for("running")
            assert busy.selections["agent"] == "build"
            assert await asyncio.to_thread(h.model.entered.wait, 5)
            if (await runtime._client.inbox(h.native))["data"]:
                # 2.2.6 can execute the system reminder before the actual
                # queued message. Early controls must not freeze the binding.
                with pytest.raises(RuntimeConflictError, match="still delivering"):
                    await runtime.steer_turn(
                        AA, h.native, "early", client_message_id="early"
                    )
            h.model.release.set()
            await h.wait_for("idle")
            h.model.pause()
            assert (await h.send("work")).ok
            await h.wait_for("running")
            assert await asyncio.to_thread(h.model.entered.wait, 5)
            steer = await runtime.steer_turn(
                AA, h.native, "steer", client_message_id="steer"
            )
            assert steer.ok and steer.result["accepted"]
            h.model.release.set()
            await h.wait_for("idle")
            assert not (await runtime._client.inbox(h.native))["data"]

            h.model.pause()
            assert (await h.send("stop")).ok
            await h.wait_for("running")
            assert await asyncio.to_thread(h.model.entered.wait, 5)
            stop = await runtime.interrupt_session(AA)
            assert stop.ok and stop.result["interrupted"]
            h.model.release.set()
            stopped = await h.wait_for("idle")
            assert stopped.status_reason == "opencode_execution_interrupted"

            h.model.fail = True
            assert (await h.send("fail")).ok
            failed = await h.wait_for("error")
            assert failed.status_reason == "opencode_execution_failed"
            h.model.fail = False
            h.lose_next_prompt = True
            uncertain = await h.send("continue")
            assert not uncertain.ok and uncertain.result["deliveryStatus"] == "unknown"
            state = await h.wait_for(
                "idle", after=failed.metadata["nativeStamp"]["busy"]
            )
            assert state.status_reason == "opencode_execution_succeeded"

            writes = list(h.writes)
            runtime = await h.attach()
            await h.wait_for("idle")
            recovered = await h.send("continue")
            assert (
                recovered.ok
                and recovered.result["nativeMessageId"] == uncertain.result["inboxId"]
            )
            assert h.writes == writes
            context = RuntimeCatalogContext(session_id=AA, external_session_id=h.native)
            assert (
                await runtime.list_agent_catalog(context=context, refresh=True)
            ).context == context
            chosen = await runtime.update_session_selections(
                AA, h.native, {"agent": "plan"}
            )
            assert chosen.result["state"]["selections"]["agent"] == "plan"
            history = (await runtime._client.message_page(h.native, limit=100))["data"]
            users = [m for m in history if m["type"] == "user"]
            assert [m["text"] for m in users] == [
                "hello",
                "hold",
                "work",
                "steer",
                "stop",
                "fail",
                "continue",
            ]
            assert users[3]["id"] == steer.result["nativeMessageId"]
            assert any(i["method"] == "timeline.sync" for i in h.sent)
            assert any(i["method"] == "session.state.updated" for i in h.sent)

    asyncio.run(run())


async def open_notice(h):
    async with asyncio.timeout(20):
        while True:
            try:
                response = await h.runtime.get_session_notice_snapshot(AA, h.native)
                if response["notices"]:
                    return response["notices"][0]
            except NoticeSnapshotNotReady:
                pass
            await asyncio.sleep(0.15)


def test_native_questions_and_permission(tmp_path):
    async def run():
        async with isolated_service(tmp_path) as h:
            options = [
                {"label": "Red", "description": "First"},
                {"label": "Blue", "description": "Second"},
            ]
            h.model.tool = (
                "question",
                {
                    "questions": [
                        {
                            "header": "Color",
                            "question": "Choose one",
                            "options": options,
                        },
                        {
                            "header": "Colors",
                            "question": "Choose several",
                            "options": options,
                            "multiple": True,
                        },
                    ]
                },
            )
            runtime = h.runtime
            first = await runtime.create_and_start_session(
                AA,
                "question",
                cwd=str(h.project),
                title="Synthetic",
                client_message_id="first",
                selections={**SELECTION, "agent": "build"},
            )
            assert first.ok
            h.native = first.result["externalSessionId"]
            await h.wait_for("waiting_approval")
            notice = await open_notice(h)
            assert notice["interactionType"] == "input_request"
            ui = notice["actions"][0]["input"]["uiSchema"]
            assert [f["type"] for f in ui["fields"]] == ["string", "multiselect"]
            assert (
                await runtime.respond_interaction(
                    AA,
                    notice["noticeId"],
                    "submit",
                    {"answers": {"q0": "Red", "q1": ["Blue", "Red"]}},
                )
            ).ok
            await h.wait_for("idle")
            before = list(h.writes)
            with pytest.raises(RuntimeConflictError):
                await runtime.respond_interaction(
                    AA, notice["noticeId"], "submit", {"answers": {}}
                )
            assert before == h.writes
            sample = h.project / "example.txt"
            sample.write_text("example", encoding="utf-8")
            h.model.tool = ("read", {"path": str(sample)})
            assert (await h.send("request permission")).ok
            await h.wait_for("waiting_approval")
            permission = await open_notice(h)
            assert (
                permission["interactionType"] == "approval"
                and "example.txt" in permission["message"]
            )
            assert (
                await runtime.respond_interaction(
                    AA, permission["noticeId"], "reject", {}
                )
            ).ok
            await h.wait_for("idle")
            assert not (await runtime._client.pending_permissions(h.native))["data"]
            stopped_busy = (await h.wait_for("idle")).metadata["nativeStamp"]["busy"]
            assert (await h.send("continue after declined tool")).ok
            await h.wait_for("idle", after=stopped_busy)

            path = runtime._client._session_path(h.native, "/form")
            form = (
                await runtime._client.write_json(
                    path,
                    {
                        "title": "Local hidden test",
                        "fields": [
                            {
                                "key": "internal",
                                "type": "string",
                                "hidden": True,
                                "required": True,
                                "default": "native-only",
                            },
                            {"key": "ok", "type": "boolean", "required": True},
                            {"key": "n", "type": "integer", "required": True},
                        ],
                    },
                )
            )["data"]
            await runtime.resynchronize(AA, h.native)
            await h.wait_for("waiting_approval")
            card = await open_notice(h)
            assert "native-only" not in str(card) and "internal" not in str(card)
            assert (
                await runtime.respond_interaction(
                    AA, card["noticeId"], "submit", {"answers": {"ok": False, "n": 0}}
                )
            ).ok
            detail = await runtime._client.read_json(path + "/" + form["id"])
            assert detail["data"]["state"]["answer"] == {
                "internal": "native-only",
                "ok": False,
                "n": 0,
            }
            await h.wait_for("idle")

    asyncio.run(run())


def test_native_only_attachments_and_steer_survive_reconnect(tmp_path):
    async def run():
        async with isolated_service(tmp_path) as h:
            runtime = h.runtime
            png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            jpg = (
                "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRo"
                "fHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIR"
                "whMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/w"
                "AARCAABAAEDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAf/xAAUEAEAAAAAAAAA"
                "AAAAAAAAAAAA/8QAFAEBAAAAAAAAAAAAAAAAAAAAAP/EABQRAQAAAAAAAAAAAAAAAAAAAAD"
                "/2gAMAwEAAhEDEQA/AL+AD//Z"
            )
            data = [
                ("图 片.png", "image/png", base64.b64decode(png)),
                ("相片.jpg", "image/jpeg", base64.b64decode(jpg)),
                ("文件 名.txt", "text/plain", "合成文本 42".encode()),
            ]
            files = tuple(
                RuntimeAttachment(
                    f"file_{i}", name, mime, len(body), hashlib.sha256(body).hexdigest()
                )
                for i, (name, mime, body) in enumerate(data)
            )

            async def download(aa, key):
                assert aa == AA
                _name, mime, body = data[int(key[-1])]
                return body, "ascii", mime

            downloader = AsyncMock(side_effect=download)
            runtime._host.base._attachment_downloader = downloader
            params = {
                "cwd": str(h.project),
                "title": "Files",
                "client_message_id": "first",
                "selections": SELECTION,
            }
            first = await runtime.create_and_start_session(
                AA, "", attachments=files, **params
            )
            assert first.ok
            h.native = first.result["externalSessionId"]
            await h.wait_for("idle")
            prompts = json.dumps(h.model.messages, ensure_ascii=False)
            assert "合成文本 42" in prompts and "文件 名.txt" in prompts
            assert "data:image/png;base64," + png in prompts
            assert "data:image/jpeg;base64," + jpg in prompts
            history = (
                await runtime._client.message(h.native, first.result["nativeMessageId"])
            )["data"]
            assert history["text"] == "" and [
                item["name"] for item in history["files"]
            ] == [x[0] for x in data]
            before = list(h.writes)
            replay = await runtime.create_and_start_session(
                AA,
                "",
                attachments=tuple(
                    replace(f, file_id=f"file_replay_{i}") for i, f in enumerate(files)
                ),
                runtime_options={"reconcileOnly": True},
                **params,
            )
            assert replay.ok and h.writes == before and downloader.await_count == 3
            h.model.pause()
            assert (await h.send("hold for file")).ok
            await h.wait_for("running")
            assert await asyncio.to_thread(h.model.entered.wait, 5)
            steer = await runtime.steer_turn(
                AA, h.native, "", attachments=files[2:], client_message_id="file-steer"
            )
            assert steer.ok
            h.model.release.set()
            await h.wait_for("idle")
            assert downloader.await_count == 4
            before = list(h.writes)
            runtime = await h.attach()
            await h.wait_for("idle")
            retry = await runtime.steer_turn(
                AA, h.native, "", attachments=files[2:], client_message_id="file-steer"
            )
            assert retry.ok and h.writes == before
            assert retry.result["nativeMessageId"] == steer.result["nativeMessageId"]
            assert (await h.send("continue after files")).ok
            await h.wait_for("idle")
            async with asyncio.timeout(12):
                while True:
                    echoes = {
                        item["source"].get("clientMessageId"): item
                        for event in h.sent
                        if event["method"] == "timeline.sync"
                        for item in event["params"]["items"]
                        if item.get("role") == "user"
                    }
                    if {"first", "hold for file", "file-steer"} <= echoes.keys():
                        break
                    await asyncio.sleep(0.1)
            assert echoes["file-steer"]["content"]["steering"] is True
            assert echoes["first"]["content"]["text"] == ""
            assert (
                echoes["file-steer"]["content"]["attachments"][0]["fileId"] == "file_2"
            )
            assert png not in repr(h.sent) and jpg not in repr(h.sent)
            assert "合成文本 42" not in repr(h.sent)

    asyncio.run(run())


def test_native_edit_replaces_latest_prompt_and_keeps_files(tmp_path):
    async def run():
        async with isolated_service(tmp_path) as h:
            runtime = h.runtime
            first = await runtime.create_and_start_session(
                AA,
                "keep",
                cwd=str(h.project),
                client_message_id="first",
                selections=SELECTION,
            )
            assert first.ok
            h.native = first.result["externalSessionId"]
            await h.wait_for("idle")

            def echoes():
                return {
                    item["id"]: item
                    for event in h.sent
                    if event["method"] == "timeline.sync"
                    for item in event["params"]["items"]
                }

            async def echo(client_id):
                async with asyncio.timeout(12):
                    while True:
                        for item in echoes().values():
                            if item["source"].get("clientMessageId") == client_id:
                                return item["id"]
                        await asyncio.sleep(0.1)

            keep = await echo("first")
            h.model.pause()
            assert (await h.send("typo")).ok
            await h.wait_for("running")
            assert await asyncio.to_thread(h.model.entered.wait, 5)
            target = await echo("typo")
            with pytest.raises(RuntimeConflictError):
                await runtime.edit_last_message(AA, h.native, keep)
            stopped = await runtime.edit_last_message(AA, h.native, target)
            assert stopped.ok and stopped.result["interrupted"]
            h.model.release.set()
            await h.wait_for("idle")
            assert not any(path.endswith("/revert/stage") for path in h.writes)
            marker = h.project / "kept.txt"
            marker.write_text("unchanged")
            result = await runtime.edit_last_message(
                AA,
                h.native,
                target,
                content="corrected",
                client_message_id="replacement",
            )
            assert result.ok, result
            await h.wait_for("idle")
            await echo("replacement")
            history = (await runtime._client.message_page(h.native, limit=50))["data"]
            assert sorted(m["text"] for m in history if m["type"] == "user") == [
                "corrected",
                "keep",
            ]
            assert marker.read_text() == "unchanged"
            assert sum(path.endswith("/revert/stage") for path in h.writes) == 1
            assert not echoes()[keep]["content"]["opencodeProjection"]["hidden"]
            async with asyncio.timeout(12):
                while not echoes()[target]["content"]["opencodeProjection"]["hidden"]:
                    await asyncio.sleep(0.1)
            before = list(h.writes)
            again = await runtime.edit_last_message(
                AA,
                h.native,
                target,
                content="corrected",
                client_message_id="replacement",
            )
            assert again.ok and before == h.writes

    asyncio.run(run())


def test_native_session_command_and_compaction(tmp_path):
    async def run():
        async with isolated_service(tmp_path) as h:
            runtime = h.runtime
            params = {
                "cwd": str(h.project),
                "title": "Commands",
                "client_message_id": "cmd-first",
                "selections": SELECTION,
            }
            first = await runtime.create_and_start_session(AA, "first", **params)
            h.native = first.result["externalSessionId"]
            await h.wait_for("idle")
            caps = await runtime.get_session_capabilities(AA, h.native)
            assert any(
                c.capability_id == "session.commands" and c.available
                for c in caps.capabilities
            )
            entries = await runtime.list_commands(AA, h.native)
            assert {c.id for c in entries if c.enabled} == {"compact", "aa-summary"}
            assert "synthetic" not in repr(entries) and "$ARGUMENTS" not in repr(
                entries
            )
            assert all(
                not c.enabled for c in entries if c.id in ("goal", "init", "review")
            )
            before = len(h.writes)
            args = {
                "command": "aa-summary",
                "raw": "/aa-summary local test",
                "args": ("local", "test"),
                "client_command_id": "project-cmd",
            }
            result = await runtime.execute_command(
                AA, external_session_id=h.native, **args
            )
            assert result.ok, result
            await h.wait_for("idle")
            assert "Summarize the following: local test" in repr(h.model.messages)
            assert (
                await runtime.execute_command(AA, external_session_id=h.native, **args)
            ).ok
            assert len(h.writes) == before + 1 and h.writes[-1].endswith("/command")
            h.model.reply = "## Objective\n- Synthetic local test.\n## Requirements\n- (none)\n## Decisions\n- (none)\n## Work State\n### Completed\n- Ran synthetic test.\n### Active\n- (none)\n### Blocked\n- (none)\n## Next Move\n1. (none)\n## Relevant Files\n- (none)\n## Important Context\n- (none)"
            compact = await runtime.execute_command(
                AA,
                "compact",
                h.native,
                raw="/compact",
                client_command_id="compact1",
            )
            assert compact.ok and h.writes[-1].endswith("/compact"), compact
            await h.wait_for("idle")
            history = (await runtime._client.message_page(h.native, limit=50))["data"]
            items = [m for m in history if m["type"] == "compaction"]
            assert len(items) == 1 and items[0]["status"] == "completed"
            assert items[0]["summary"].startswith("## Objective")
            h.model.reply = "AA local reply"
            runtime = await h.attach()
            await h.wait_for("idle")
            assert (
                await runtime.execute_command(
                    AA,
                    "compact",
                    h.native,
                    raw="/compact",
                    client_command_id="compact1",
                )
            ).ok
            assert len(h.writes) == before + 2
            assert (await h.send("after compact")).ok
            await h.wait_for("idle")

    asyncio.run(run())
