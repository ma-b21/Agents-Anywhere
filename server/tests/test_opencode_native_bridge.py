"""Opt-in complete loopback bridge using two locked interpreters, no real model."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn
from opencode_peer_process import peer_process
from test_backend_mvp import auth_headers

from agent_server.app import create_app
from agent_server.core.client_features import OPENCODE_UI_FEATURE

pytestmark = pytest.mark.skipif(
    not all(
        os.environ.get(name)
        for name in ("AA_TEST_OPENCODE_CLI", "OPENCODE_CONNECTOR_TEST_PYTHON")
    ),
    reason="opt in with isolated CLI and Connector interpreter",
)
CONNECTOR = Path(__file__).resolve().parents[2] / "connector"
FEATURES = {"X-AA-Client-Features": OPENCODE_UI_FEATURE}
MODEL = 'opencode-model:["aa-local","aa-test","fast"]'


def until(read, condition=bool, *, seconds=25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = read()
        if condition(result):
            return result
        time.sleep(0.1)
    raise AssertionError("Bridge condition did not become true")


@contextlib.contextmanager
def loopback(tmp_path, monkeypatch):
    for name, value in {
        "AGENT_SERVER_RUNTIME_RPC_TIMEOUT_SECONDS": "25",
        "AGENT_SERVER_SESSION_RPC_TIMEOUT_SECONDS": "25",
        "AGENT_SERVER_DATA_DIR": str(tmp_path / "api"),
        "AGENT_SERVER_ATTACHMENTS_ROOT": str(tmp_path / "api" / "attachments"),
    }.items():
        monkeypatch.setenv(name, value)
    # A test database path normally disables Redis. Only use an explicitly
    # supplied, disposable local instance for the distributed variant.
    redis_url = os.environ.get("AA_TEST_OPENCODE_REDIS_URL")
    if redis_url:
        address = urlsplit(redis_url)
        if address.scheme != "redis" or address.hostname != "127.0.0.1":
            raise ValueError("Use a disposable loopback Redis for this test")
    app = create_app(tmp_path / "api.sqlite3", redis_url=redis_url)
    assert app.state.redis.distributed == bool(redis_url)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        service = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                access_log=False,
                log_config=None,
                timeout_graceful_shutdown=4,
            )
        )
        thread = threading.Thread(
            target=service.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        try:
            until(lambda: service.started)
            with httpx.Client(
                base_url=url + "/api/v2", timeout=35, trust_env=False
            ) as api:
                api.app = app
                yield url, api
        finally:
            service.should_exit = True
            thread.join(timeout=15)
            assert not thread.is_alive()


@contextlib.contextmanager
def peer(tmp_path, url, connector):
    root = tmp_path / "native"
    root.mkdir()
    python = Path(os.environ["OPENCODE_CONNECTOR_TEST_PYTHON"])
    assert python.is_absolute() and python.is_file()
    env = {
        name: os.environ[name]
        for name in (
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "PROCESSOR_ARCHITECTURE",
            "OS",
            "SystemDrive",
            "AA_TEST_OPENCODE_CLI",
        )
        if name in os.environ
    }
    env.update(
        PYTHONUTF8="1",
        PYTHONPATH=str(CONNECTOR),
        PATH=os.defpath,
        HOME=str(root),
        USERPROFILE=str(root),
        APPDATA=str(root),
        LOCALAPPDATA=str(root),
        TMP=str(root),
        TEMP=str(root),
        TMPDIR=str(root),
        AGENT_CONNECTOR_DATA_DIR=str(root / "connector"),
        AGENT_CONNECTOR_ATTACHMENTS_ROOT=str(root / "attachments"),
        AGENT_CONNECTOR_KV_FILE=str(root / "connector" / "kv.json"),
    )
    args = [
        str(python),
        "-B",
        "-u",
        str(CONNECTOR / "tests" / "opencode_native_peer.py"),
    ]
    reader = None
    try:
        with peer_process(args, cwd=root, env=env) as process:
            call, reader = peer_channel(process)
            paths = call(
                url=url,
                id=connector["connector"]["id"],
                token=connector["connectorToken"],
            )
            yield paths, call
    finally:
        if reader is not None:
            reader.join(timeout=2)
            assert not reader.is_alive()


def peer_channel(process):
    replies = queue.Queue()

    def receive():
        for line in process.stdout:
            replies.put(line)
        replies.put(None)

    def call(action=None, **kwargs):
        if action:
            kwargs["action"] = action
        process.stdin.write(json.dumps(kwargs) + "\n")
        process.stdin.flush()
        response = replies.get(timeout=35)
        if response is None:
            raise AssertionError("Connector peer exited unexpectedly")
        return json.loads(response)

    reader = threading.Thread(target=receive, daemon=True)
    reader.start()
    return call, reader


def checked(response):
    if not response.is_success:
        raise AssertionError(
            f"{response.request.method} {response.request.url.path} "
            f"HTTP {response.status_code}"
        )
    return response.json()


def configure_project(api, connector_id, headers, paths, call):
    base = f"/connectors/{connector_id}"
    discovery = until(
        lambda: api.post(base + "/runtime-types/discover", headers=headers, json={}),
        lambda response: response.status_code not in (409, 502, 503),
    )
    assert "opencode" in json.dumps(checked(discovery))
    project = checked(
        api.post(
            "/projects",
            headers=headers,
            json={
                "name": "Local project",
                "connectorId": connector_id,
                "workspacePath": paths["project"],
            },
        )
    )["project"]
    config = {"executablePath": paths["cli"]}
    creation = api.post(
        base + "/runtimes",
        headers=headers,
        json={
            "runtimeType": "opencode",
            "name": "OpenCode",
            "config": config,
            "active": True,
        },
    )
    assert creation.status_code == 502
    assert creation.json()["detail"]["code"] == "source_continuity_unverified"
    listing = checked(api.get(base + "/runtimes", headers=headers))
    available = [r for r in listing["runtimes"] if r["runtimeType"] == "opencode"]
    assert len(available) == 1
    runtime_id = available[0]["runtimeId"]
    route = base + "/runtimes/" + runtime_id

    def runtime():
        rows = checked(api.get(base + "/runtimes", headers=headers))
        return next(r for r in rows["runtimes"] if r["runtimeId"] == runtime_id)

    challenge = until(runtime, lambda r: r["status"] == "error")
    match = re.search(
        r"sourceDecision=new and sourceConfirmation=([a-f0-9]{64})",
        challenge["error"]["message"],
    )
    assert match and call("calls") == 0
    checked(
        api.put(
            route + "/config",
            headers=headers,
            json={
                "config": {
                    **config,
                    "sourceDecision": "new",
                    "sourceConfirmation": match[1],
                }
            },
        )
    )
    until(runtime, lambda r: r["status"] == "running")
    return route, {
        "connectorId": connector_id,
        "projectId": project["id"],
        "runtime": "opencode",
        "runtimeId": runtime_id,
        "title": "Loopback",
        "content": "hello from AA",
        "clientMessageId": "bridge-start",
        "selections": {"agent": "build", "model": MODEL},
    }


@dataclass(repr=False)
class Bridge:
    url: str
    api: httpx.Client
    headers: dict
    call: Callable
    body: dict
    session: dict

    @property
    def scope(self):
        return f"/sessions/{self.session['id']}"

    def wait_state(self, status):
        def state():
            result = checked(
                self.api.get(self.scope + "/runtime/state", headers=self.headers)
            )
            return result["state"]

        return until(state, lambda row: row and row["status"] == status)


@contextlib.contextmanager
def connected_session(tmp_path, monkeypatch):
    with loopback(tmp_path, monkeypatch) as (url, api):
        headers = {**auth_headers(api), **FEATURES}
        connector = checked(
            api.post("/connectors", headers=headers, json={"name": "Loopback"})
        )
        connector_id = connector["connector"]["id"]
        with peer(tmp_path, url, connector) as (paths, call):
            route, body = configure_project(api, connector_id, headers, paths, call)
            created = checked(
                api.post("/sessions/create-and-start", headers=headers, json=body)
            )
            session = created["session"]
            assert created["connectorResult"]["accepted"] and session["takeover"]
            bridge = Bridge(url, api, headers, call, body, session)
            bridge.wait_state("idle")
            assert call("calls") >= 1
            rows = call("history", session=session["externalSessionId"])
            assert [text for _, text in rows] == [body["content"]]
            yield bridge
            checked(api.put(route + "/active", headers=headers, json={"active": False}))


def test_native_edit_across_clients(tmp_path, monkeypatch):
    with connected_session(tmp_path, monkeypatch) as bridge:
        api, first, call, scope = bridge.api, bridge.headers, bridge.call, bridge.scope
        second = {**auth_headers(api), **FEATURES}
        route = scope + "/runtime/messages/edit-last"

        def users(headers):
            items = checked(
                api.get(
                    scope + "/timeline",
                    headers=headers,
                    params={"mode": "latest", "limit": 100},
                )
            )["items"]
            return [item for item in items if item["role"] == "user"]

        def capability():
            caps = checked(api.get(scope + "/runtime/capabilities", headers=second))[
                "capabilitySet"
            ]
            return next(
                cap
                for cap in caps["capabilities"]
                if cap["capabilityId"] == "session.send_message"
            )

        assert capability()["metadata"]["editLastMessage"] is True
        original = until(lambda: users(first))[0]
        assert original["source"]["itemType"] == "message"
        attachment = checked(
            api.post(
                scope + "/attachments",
                headers=first,
                files={"files": ("附件.txt", b"edit file", "text/plain")},
            )
        )["attachments"][0]
        files = [{"fileId": attachment["fileId"]}]
        call("pause")
        checked(
            api.post(
                scope + "/runtime/messages",
                headers=first,
                json={
                    "content": "typo",
                    "clientMessageId": "bridge-typo",
                    "attachments": files,
                },
            )
        )
        assert call("entered")
        bridge.wait_state("running")
        target = until(lambda: users(second), lambda rows: len(rows) == 2)[-1]
        assert target["content"]["attachments"][0]["fileId"] == attachment["fileId"]
        assert capability()["metadata"]["editLastMessage"] is True
        stop = {"action": "stop", "targetItemId": target["id"]}
        assert checked(api.post(route, headers=second, json=stop))["result"][
            "interrupted"
        ]
        call("release")
        bridge.wait_state("idle")
        assert [r["id"] for r in users(first)] == [original["id"], target["id"]]

        resend = {
            "action": "resend",
            "targetItemId": target["id"],
            "content": "corrected",
            "clientMessageId": "bridge-corrected",
            "attachments": files,
        }
        assert checked(api.post(route, headers=second, json=resend))["result"][
            "accepted"
        ]
        bridge.wait_state("idle")
        for client in (first, second):
            rows = until(
                partial(users, client),
                lambda rows: (
                    [row["content"]["text"] for row in rows]
                    == ["hello from AA", "corrected"]
                ),
            )
            assert rows[0]["id"] == original["id"]
            assert (
                rows[1]["content"]["attachments"][0]["fileId"] == attachment["fileId"]
            )
        before = call("writes")
        stale = api.post(
            route, headers=first, json={**resend, "clientMessageId": "stale-id"}
        )
        assert stale.status_code == 409 and call("writes") == before
        assert [
            text
            for _, text in call("history", session=bridge.session["externalSessionId"])
        ] == ["hello from AA", "corrected"]


def test_native_discovery_source_and_remote_session(tmp_path, monkeypatch):
    with connected_session(tmp_path, monkeypatch) as bridge:
        api, headers, call = bridge.api, bridge.headers, bridge.call
        sid = bridge.session["id"]
        native = bridge.session["externalSessionId"]
        scope = bridge.scope
        wait_state = bridge.wait_state
        # Three independent logins use the same feature and wire format.
        second = {**auth_headers(api), **FEATURES}
        third = {**auth_headers(api), **FEATURES}
        logins = len({h["Authorization"] for h in (headers, second, third)})
        assert logins == 3

        def post(client, action, **params):
            value = checked(
                api.post(scope + "/runtime/" + action, headers=client, json=params)
            )
            assert value.get("ok", True) and value.get("result", {}).get("ok", True)
            return value.get("result", value)

        def items(client):
            result = checked(
                api.get(
                    scope + "/timeline",
                    headers=client,
                    params={"mode": "latest", "limit": 100},
                )
            )
            return result["items"]

        def users(client):
            return [
                (
                    i["content"].get("text"),
                    i["source"].get("clientMessageId"),
                    i["source"]["itemId"],
                )
                for i in items(client)
                if i["role"] == "user" and i["type"] == "message"
            ]

        def pending(kind):
            def notice():
                response = api.get(scope + "/runtime/notices", headers=third)
                if response.status_code in (409, 503):
                    return None
                return next(
                    (
                        c
                        for c in checked(response)["notices"]
                        if c.get("interactionType") == kind and c["status"] == "open"
                    ),
                    None,
                )

            return until(notice)

        original_writes = call("writes")
        legacy = api.post(
            scope + "/runtime/messages",
            headers={"Authorization": headers["Authorization"]},
            json={"content": "unsupported", "clientMessageId": "bridge-old"},
        )
        assert legacy.status_code == 409
        detail = legacy.json()["detail"]
        assert detail["code"] == "client_upgrade_required"
        assert detail["requiredFeatures"] == [OPENCODE_UI_FEATURE]
        assert call("writes") == original_writes
        replay = checked(
            api.post("/sessions/create-and-start", headers=second, json=bridge.body)
        )
        assert replay["session"]["id"] == sid and call("writes") == original_writes
        for kind, item in (("agent", "plan"), ("model", "aa-test")):
            catalog = checked(
                api.get(scope + "/runtime/catalogs/" + kind, headers=headers)
            )["catalog"]
            encoded = json.dumps(catalog)
            assert (
                item in encoded
                and "apiKey" not in encoded
                and "synthetic" not in encoded
            )
        patched = checked(
            api.patch(
                scope + "/runtime/selections",
                headers=third,
                json={"selections": {"agent": "build"}},
            )
        )
        assert patched["state"]["selections"]["agent"] == "build"
        call("pause")
        post(headers, "messages", content="work", clientMessageId="bridge-work")
        assert call("entered")
        wait_state("running")
        steered = post(
            second, "steer", content="adjust", clientMessageId="bridge-steer"
        )
        assert steered["accepted"]
        after_steer = call("writes")
        duplicate = post(
            third, "steer", content="adjust", clientMessageId="bridge-steer"
        )
        assert duplicate["accepted"] and call("writes") == after_steer
        call("release")
        wait_state("idle")
        rows = call("history", session=native)
        assert [t for _, t in rows] == ["hello from AA", "work", "adjust"]
        expected = [
            (t, "bridge-" + key, mid)
            for (mid, t), key in zip(rows, ["start", "work", "steer"], strict=True)
        ]
        for client in (headers, second, third):
            assert until(partial(users, client), lambda u: len(u) >= 3) == expected

        attachment = checked(
            api.post(
                scope + "/attachments",
                headers=headers,
                files={"files": ("中文 附件.txt", b"private test bytes", "text/plain")},
            )
        )["attachments"][0]
        file_id = attachment["fileId"]
        post(
            headers,
            "messages",
            content="",
            attachments=[{"fileId": file_id}],
            clientMessageId="bridge-attachment",
        )
        wait_state("idle")

        def attached():
            return next(
                (
                    row
                    for row in items(second)
                    if row["source"].get("clientMessageId") == "bridge-attachment"
                ),
                None,
            )

        row = until(attached)
        assert file_id in json.dumps(row["content"])
        assert "private test bytes" not in json.dumps(row)
        assert "base64," not in json.dumps(row)
        stored = checked(api.get(scope + "/attachments/" + file_id, headers=third))
        assert stored["contentBase64"] == "cHJpdmF0ZSB0ZXN0IGJ5dGVz"

        call("permission")
        post(
            second,
            "messages",
            content="read test file",
            clientMessageId="bridge-read",
        )
        wait_state("waiting_approval")
        card = pending("approval")
        assert "fixture.txt" in card["message"]
        post(third, "notices/" + card["noticeId"] + "/respond", actionId="reject")
        wait_state("idle")
        call("question")
        post(headers, "messages", content="ask", clientMessageId="bridge-question")
        wait_state("waiting_approval")
        question = pending("input_request")
        post(
            second,
            "notices/" + question["noticeId"] + "/respond",
            actionId="submit",
            input={"answers": {"q0": "Blue"}},
        )
        wait_state("idle")
        commands = checked(api.get(scope + "/runtime/commands", headers=third))
        assert "aa-summary" in json.dumps(commands)
        request = {
            "command": "aa-summary",
            "args": ["one"],
            "raw": "/aa-summary one",
            "clientCommandId": "bridge-command",
        }
        post(third, "commands", **request)
        wait_state("idle")
        before = call("writes")
        post(third, "commands", **request)
        assert call("writes") == before and before[-1].endswith("/command")
        call("pause")
        post(
            second,
            "messages",
            content="interrupt me",
            clientMessageId="bridge-interrupt",
        )
        assert call("entered")
        wait_state("running")
        post(headers, "interrupt")
        call("release")
        assert wait_state("idle")["statusReason"] == "opencode_execution_interrupted"
        assert [t for _, t in call("history", session=native)].count("adjust") == 1
        checked(api.delete(scope + "/takeover", headers=headers))
        assert call("cli", session=native) == 0
        native_rows = call("history", session=native)
        assert native_rows[-1][1] == "native turn"
        for client in (second, third):
            projected = until(
                partial(users, client), lambda u: u and u[-1][0] == "native turn"
            )
            assert projected[-1] == ("native turn", None, native_rows[-1][0])
        checked(api.post(scope + "/takeover", headers=third, json={}))
        wait_state("idle")
        post(
            headers,
            "messages",
            content="after native",
            clientMessageId="bridge-return",
        )
        wait_state("idle")
        assert [t for _, t in call("history", session=native)][-2:] == [
            "native turn",
            "after native",
        ]
        before = call("writes")
        changed = checked(
            api.patch(
                scope + "/runtime/selections",
                headers=third,
                json={"selections": {"agent": "plan"}},
            )
        )["state"]
        assert changed["externalSessionId"] == native
        assert changed["selections"]["agent"] == "plan"
        assert call("writes")[len(before) :] == [f"/api/session/{native}/agent"]
        assert wait_state("idle")["selections"]["agent"] == "plan"
