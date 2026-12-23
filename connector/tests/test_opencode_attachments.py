import asyncio
import base64
import hashlib
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_opencode_control import create, rig
from test_opencode_timeline_batches import flatten, plan
from test_opencode_timeline_index import layout, setup
from test_opencode_timeline_parts import prepare

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import (
    RuntimeAttachment,
    RuntimeAttachmentContent,
    RuntimeConflictError,
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode.attachments import MAX_BYTES, manifest, native_manifest
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.control_store import digest
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.timeline import project_native_message
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.server.transfers import download_attachment

BODY = "isolated attachment 中文".encode()
FILE = RuntimeAttachment(
    "file_example",
    "文件 名.txt",
    "text/plain",
    len(BODY),
    hashlib.sha256(BODY).hexdigest(),
)
RECEIVED = RuntimeAttachmentContent(
    FILE.file_id, "ascii-only", "text/plain; charset=utf-8", BODY
)
NATIVE = {
    "data": base64.b64encode(BODY).decode(),
    "mime": "text/plain",
    "name": FILE.name,
    "source": {"type": "inline"},
}


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "../private.txt"},
        {"name": "C:\\files\\test.txt"},
        {"name": "a\u2028b"},
        {"file_id": "https://example.com/test"},
        {"file_id": "file_../test"},
        {"size": True},
        {"size": None},
        {"size": 0},
        {"size": MAX_BYTES + 1},
        {"sha256": None},
        {"sha256": "x" * 64},
        {"media_type": "application/pdf"},
    ],
)
def test_invalid_references_do_not_even_create_a_session(tmp_path, changes):
    async def run():
        c, n, _ = await rig(tmp_path)
        async with c.client:
            c.download = AsyncMock()
            with pytest.raises(RuntimeInvalidRequestError):
                await create(c, tmp_path, attachments=(replace(FILE, **changes),))
            assert not n.writes
            c.download.assert_not_awaited()

    asyncio.run(run())


def test_limits_are_aggregate_and_native_payloads_are_never_followed():
    assert manifest([replace(FILE, size=MAX_BYTES)])[0]["size"] == MAX_BYTES
    with pytest.raises(RuntimeInvalidRequestError):
        manifest([FILE, FILE])
    with pytest.raises(RuntimeInvalidRequestError):
        manifest([FILE, replace(FILE, file_id="file_1", size=MAX_BYTES)])
    with pytest.raises(RuntimeInvalidRequestError):
        manifest([replace(FILE, file_id=f"file_{i}") for i in range(11)])
    for bad in ("uri", "data", "name", "source", "mime"):
        if bad != "uri":
            assert native_manifest([{**NATIVE, bad: "https://invalid/"}]) is None
    assert native_manifest([{"uri": "https://invalid/"}]) is None
    assert native_manifest([NATIVE]) == manifest([FILE])


def test_attachments_only_replay_and_queue_identity_are_bound_to_content(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        c.download = AsyncMock(return_value=RECEIVED)
        async with c.client:
            params = {
                "cwd": str(tmp_path),
                "client_message_id": "c1",
                "attachments": (FILE,),
            }
            first = await c.create("aa", "", **params)
            native, msg = first.result["externalSessionId"], first.result["inboxId"]
            assert first.ok and n.writes[-1][1]["text"] == ""
            assert n.writes[-1][1]["files"] == [
                {
                    "source": {"type": "inline"},
                    "name": FILE.name,
                    "uri": "data:text/plain;base64," + NATIVE["data"],
                }
            ]
            c.download.assert_awaited_once_with("aa", FILE.file_id)
            assert (
                await c.create(
                    "aa", "", runtime_options={"reconcileOnly": True}, **params
                )
            ).ok
            assert (await c.create("aa", "", **params)).ok
            for changes in ({"name": "different.txt"}, {"sha256": "0" * 64}):
                with pytest.raises(RuntimeConflictError):
                    await c.create(
                        "aa",
                        "",
                        **{**params, "attachments": (replace(FILE, **changes),)},
                    )
            assert len(n.writes) == 2 and c.download.await_count == 1
            n.running = True
            n.sessions[native]["time"]["busy"] = 10
            n.inboxes[native][0]["payload"]["files"] = [NATIVE]
            with pytest.raises(RuntimeConflictError, match="still delivering"):
                await c.interrupt("aa")
            assert not c.store.binding(c.source.generation, native)["frozen"]

        c, n, _ = await rig(tmp_path, n)
        async with c.client:

            def project(file):
                return project_native_message(
                    {
                        "id": msg,
                        "type": "user",
                        "text": "",
                        "files": [file],
                        "time": {"created": 3},
                    },
                    native_session_id=native,
                    identity=c.identity,
                    source=c.source,
                    runtime_id="rti",
                    first_order_seq=0,
                    revision=1,
                )

            item = project(NATIVE)
            assert item.complete
            assert item.items[0].content["attachments"] == [
                {"fileId": FILE.file_id, **manifest([FILE])[0]}
            ]
            assert item.items[0].source["clientMessageId"] == "c1"
            assert NATIVE["data"] not in repr(item)
            mismatch = project({**NATIVE, "data": "aGk="})
            assert (
                not mismatch.complete
                and "fileId" not in mismatch.items[0].content["attachments"][0]
            )
            for path in tmp_path.rglob("*"):
                if path.is_file():
                    data = path.read_bytes()
                    assert (
                        BODY not in data
                        and FILE.name.encode() not in data
                        and NATIVE["data"].encode() not in data
                    )

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    [
        replace(RECEIVED, file_id="file_other"),
        replace(RECEIVED, content=b"invalid"),
        replace(RECEIVED, media_type="image/jpeg"),
        RuntimeError("sensitive url"),
    ],
)
def test_invalid_download_rejects_before_selection_and_retry_is_safe(tmp_path, invalid):
    async def run():
        c, n, _ = await rig(tmp_path)
        async with c.client:
            first = await create(c, tmp_path)
            native = first.result["externalSessionId"]
            n.inboxes.clear()
            c.download = AsyncMock(side_effect=[invalid, RECEIVED])
            params = {"attachments": (FILE,), "client_message_id": "file2"}
            with pytest.raises(
                (RuntimeInvalidRequestError, RuntimeUnavailableError)
            ) as e:
                await c.send("aa", native, "", **params)
            assert "sensitive" not in str(e.value) and len(n.writes) == 2
            n.mode = "timeout-admitted"
            assert not (await c.send("aa", native, "", **params)).ok
            assert (await c.send("aa", native, "", **params)).ok
            with pytest.raises(RuntimeConflictError):
                await c.send("aa", native, "different", **params)
            assert c.download.await_count == 2 and len(n.writes) == 3

    asyncio.run(run())


def test_download_failure_keeps_confirmed_empty_session_usable(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        async with c.client:
            c.download = AsyncMock(side_effect=OSError())
            failed = await create(c, tmp_path, attachments=(FILE,))
            assert (
                not failed.ok
                and failed.result["created"]
                and failed.result["deliveryStatus"] == "rejected"
            )
            assert len(n.writes) == 1
            result = await c.send(
                "aa",
                failed.result["externalSessionId"],
                "next",
                client_message_id="other",
            )
            assert result.ok

    asyncio.run(run())


def test_bounded_server_transfer_refreshes_once_and_never_follows_redirects():
    async def run():
        responses = [
            httpx.Response(401),
            httpx.Response(200, content=BODY, headers={"Content-Type": "text/plain"}),
            httpx.Response(302, headers={"Location": "https://invalid.example/"}),
            httpx.Response(200, content=b"x" * (MAX_BYTES + 1)),
        ]
        calls = []

        def handle(request):
            calls.append(request)
            assert request.url.host == "aa.local" and request.url.path.endswith(
                "/opencode-a/attachments/file_1/content"
            )
            return responses.pop(0)

        provider = AsyncMock(side_effect=["first", "next", "next", "next"])

        async def download():
            return await download_attachment(
                "https://aa.local",
                "opencode-a",
                "file_1",
                provider,
                lambda timeout: httpx.AsyncClient(
                    transport=httpx.MockTransport(handle), follow_redirects=True
                ),
            )

        assert (await download())[0] == BODY
        assert provider.await_args.kwargs == {"force": True}
        from connector.server.errors import ConnectorNetworkError

        for _ in range(2):
            with pytest.raises(ConnectorNetworkError):
                await download()
        assert len(calls) == 4

    asyncio.run(run())


def test_native_large_history_page_retries_same_cursor_with_a_smaller_limit():
    async def run():
        calls = []

        def handle(request):
            cursor = request.url.params.get("cursor")
            limit = int(request.url.params["limit"])
            calls.append((cursor, limit))
            if not cursor:
                return httpx.Response(
                    200, json={"data": [1], "cursor": {"next": "cursor1"}}
                )
            if cursor == "cursor2":
                return httpx.Response(200, json={"data": [4, 5, 6, 7], "cursor": {}})
            if limit > 2:
                return httpx.Response(
                    200,
                    content=b" " * 2000,
                    headers={"Content-Type": "application/json"},
                )
            return httpx.Response(
                200, json={"data": [2, 3], "cursor": {"next": "cursor2"}}
            )

        client = OpenCodeClient(
            OpenCodeEndpoint("http://127.0.0.1:4096"),
            transport=httpx.MockTransport(handle),
            limits=OpenCodeClientLimits(max_json_bytes=1024, max_pages=3),
        )
        async with client:
            rows = [
                page["data"]
                async for page in client.iter_message_pages("ses_a", limit=8)
            ]
        assert rows == [[1], [2, 3], [4, 5, 6, 7]]
        assert calls == [
            (None, 8),
            ("cursor1", 8),
            ("cursor1", 4),
            ("cursor1", 2),
            ("cursor2", 8),
        ]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["queue", "steer"])
def test_attachment_identity_survives_canonical_wire_and_rejects_tampering(
    tmp_path, kind
):
    async def run():
        _, identity, source, index = await setup(
            tmp_path, kv=JsonKeyValueStore(tmp_path / "kv.json")
        )
        native = "ses_one"
        layout(index, source, ["msg_one"])
        ledger = PartLedger(index, runtime_id="rti")
        args = {
            "identity": identity,
            "source": source,
            "native_session_id": native,
            "runtime_id": "rti",
        }
        key = source.generation, native
        store = identity.controls
        store.bind(*key, identity.session_id(source, native))
        store.prepare(
            *key, "files-msg_one", digest(manifest([FILE])), "options", FILE.file_id
        )
        store.prepare(*key, "msg_one", digest("synthetic"), kind, "original-id")
        item = project_native_message(
            {
                "id": "msg_one",
                "type": "user",
                "text": "",
                "files": [NATIVE],
                "time": {"created": 1},
            },
            first_order_seq=0,
            revision=1,
            **args,
        )
        item.items[0].source["clientMessageId"] = "untrusted"
        prepared = prepare(ledger, args, item)
        final = flatten(plan(prepared, args))[0]
        assert final["source"]["clientMessageId"] == "original-id"
        assert final["content"]["attachments"][0]["fileId"] == FILE.file_id
        assert final["content"]["text"] == "" and NATIVE["data"] not in repr(final)
        prepared.items[0].source["clientMessageId"] = "untrusted"
        with pytest.raises(OpenCodeProtocolError):
            plan(prepared, args)
        del prepared.items[0].source["clientMessageId"]
        with pytest.raises(OpenCodeProtocolError):
            plan(prepared, args)

    asyncio.run(run())
