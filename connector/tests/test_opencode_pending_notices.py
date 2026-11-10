from __future__ import annotations

import asyncio
import copy
import gc
import inspect
import weakref
from dataclasses import FrozenInstanceError, replace

import httpx
import pytest
from test_opencode_client import fixture
from test_opencode_identity import MemoryKV, admitted

from connector.runtime_protocol.notice_delivery import validate_notice
from connector.runtimes.opencode import client as client_module
from connector.runtimes.opencode import pending_notices as module
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.pending_notices import (
    PendingNoticeReader,
    pending_notice_id,
)
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.runtimes.opencode.window import LiveEventWindow

NATIVE = "ses_fixture_a"
PATHS = (f"/api/session/{NATIVE}/permission", f"/api/session/{NATIVE}/form")


def responses():
    return [
        copy.deepcopy(fixture(name)["response"]["json"])
        for name in ("permission.pending", "forms.pending")
    ]


async def setup(*, values=None, hook=None, limits=None):
    kv = MemoryKV()
    identity, source, _ = await admitted(kv)
    window = LiveEventWindow()
    window.open()
    values = values if values is not None else responses()
    requests = []

    async def handle(request):
        assert request.method == "GET" and not request.url.query
        index = PATHS.index(request.url.path)
        requests.append(request.url.path)
        if hook:
            await hook(index, identity, window)
        value = values[index]
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    client = OpenCodeClient(
        OpenCodeEndpoint("http://127.0.0.1:43210"),
        transport=httpx.MockTransport(handle),
        limits=limits,
    )
    reader = PendingNoticeReader(
        client=client,
        identity=identity,
        source=source,
        window=window,
        runtime_id="rti_fixture",
    )
    return kv, identity, source, window, client, reader, requests


async def change_reader_connection(reader, kind, replacements, unexpected_requests):
    client = reader._client
    if kind == "client":

        async def unexpected(request):
            unexpected_requests.append(request.url.path)
            return httpx.Response(200, json={"data": []})

        replacement = OpenCodeClient(
            client.endpoint,
            limits=client.limits,
            transport=httpx.MockTransport(unexpected),
        )
        replacements.append(replacement)
        reader._client = replacement
    elif kind == "endpoint":
        reader._client._endpoint = replace(client.endpoint)
    elif kind == "limits":
        reader._client.limits = replace(client.limits)
    else:
        await client.aclose()


@pytest.mark.parametrize("stage", ["before", "permission", "form", "yield"])
@pytest.mark.parametrize("kind", ["client", "endpoint", "limits", "closed"])
def test_original_connection_objects_and_open_state_are_checked_at_every_read_boundary(
    monkeypatch, stage, kind
):
    async def run():
        replacements, unexpected_requests = [], []
        reader = None

        async def change():
            await change_reader_connection(
                reader, kind, replacements, unexpected_requests
            )

        async def hook(index, _identity, _window):
            if stage == ("permission", "form")[index]:
                await change()

        kv, _, _, window, client, reader, requests = await setup(hook=hook)
        before = copy.deepcopy(kv.values)
        ticket = window.begin_session(NATIVE)
        try:
            if stage == "before":
                await change()
            elif stage == "yield":

                async def changed_yield(_):
                    await change()

                monkeypatch.setattr(module.asyncio, "sleep", changed_yield)
            with pytest.raises(OpenCodeCalibrationChanged) as caught:
                await reader.read(NATIVE, ticket=ticket)
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            expected = [] if stage == "before" else list(PATHS[:1])
            if stage in {"form", "yield"}:
                expected = list(PATHS)
            assert requests == expected and unexpected_requests == []
            assert kv.values == before and window.is_current(ticket)
        finally:
            for resource in (client, *replacements):
                await resource.aclose()
                assert resource._closed and not resource._responses

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["noncallable", "async", "coroutine", "future", "false"]
)
def test_pending_read_guard_requires_synchronous_none_before_any_get(kind):
    async def run():
        kv, _, _, window, client, reader, requests = await setup()
        before = copy.deepcopy(kv.values)
        coroutines = []
        future = asyncio.get_running_loop().create_future()

        async def async_guard():
            return None

        def coroutine_guard():
            result = async_guard()
            coroutines.append(result)
            return result

        guard = {
            "noncallable": "complete",
            "async": async_guard,
            "coroutine": coroutine_guard,
            "future": lambda: future,
            "false": lambda: False,
        }[kind]
        try:
            with pytest.raises(TypeError if kind == "noncallable" else ValueError):
                await reader.read(
                    NATIVE, ticket=window.begin_session(NATIVE), guard=guard
                )
            assert requests == [] and kv.values == before
            assert all(
                inspect.getcoroutinestate(result) == inspect.CORO_CLOSED
                for result in coroutines
            )
        finally:
            future.cancel()
            await client.aclose()
            assert client._closed and not client._responses

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["endpoint", "limits", "ticket", "source"])
def test_pending_guard_returning_none_is_rechecked_before_first_get(kind):
    async def run():
        kv, identity, _, window, client, reader, requests = await setup()
        before = copy.deepcopy(kv.values)
        ticket = window.begin_session(NATIVE)

        def guard():
            if kind == "endpoint":
                client._endpoint = replace(client.endpoint)
            elif kind == "limits":
                client.limits = replace(client.limits)
            elif kind == "ticket":
                window.require_runtime_reconcile()
            else:
                identity.fence()

        try:
            with pytest.raises(
                SourceIdentityError if kind == "source" else OpenCodeCalibrationChanged
            ):
                await reader.read(NATIVE, ticket=ticket, guard=guard)
            assert requests == [] and kv.values == before
        finally:
            await client.aclose()
            assert client._closed and not client._responses

    asyncio.run(run())


def test_pinned_fixtures_project_safe_fixed_wire_without_writes_or_ack():
    async def run():
        kv, identity, source, window, client, reader, requests = await setup()
        original = copy.deepcopy(kv.values)
        writes = kv.writes
        ticket = window.begin_session(NATIVE)
        async with client:
            result = await reader.read(NATIVE, ticket=ticket)
        assert requests == list(PATHS)
        assert (result.permission_count, result.form_count) == (1, 1)
        assert result.session_id == identity.session_id(source, NATIVE)
        assert isinstance(result.payload, bytes)
        assert window.is_current(ticket) and window.dirty_sessions == (NATIVE,)
        assert kv.values == original and kv.writes == writes
        notices = result.notices()
        assert len({n["noticeId"] for n in notices}) == 2
        for n, kind in zip(notices, ("permission", "form"), strict=True):
            assert validate_notice(n, result.session_id) == n
            assert n["source"] == {"runtime": "opencode", "runtimeId": "rti_fixture"}
            assert n["type"] == "notification" and n["status"] == "open"
            assert n["revision"] == 1 and n["responseRequired"] is False
            assert n["blocking"] is None and n["interactionType"] is None
            assert n["actions"] == [] and n["context"] == {}
            assert n["metadata"] == {
                "sourceGeneration": source.generation,
                "opencodePendingKind": kind,
                "readOnly": True,
            }
        assert "payload" not in repr(result) and "strategy" not in repr(result)
        notices[0]["title"] = "mutated"
        assert result.notices()[0]["title"] != "mutated"
        with pytest.raises(FrozenInstanceError):
            result.payload = b"[]"

    asyncio.run(run())


def test_native_hidden_defaults_urls_titles_metadata_and_ids_never_leave_reader():
    async def run():
        values = responses()
        permission, form = (v["data"][0] for v in values)
        permission.update(
            id="per_PRIVATE_ID",
            action="PRIVATE_ACTION",
            resources=["D:/PRIVATE_RESOURCE", "https://private.invalid/permission"],
            metadata={"secret": "PRIVATE_METADATA"},
            message="PRIVATE_MESSAGE",
        )
        form.update(
            title="PRIVATE_TITLE",
            id="frm_PRIVATE_ID",
            metadata={"secret": "PRIVATE_FORM_METADATA"},
            fields=[
                {
                    "key": "secret",
                    "type": "string",
                    "hidden": True,
                    "default": "PRIVATE_DEFAULT",
                },
                {"key": "ext", "type": "external", "url": "https://private.invalid/"},
                {
                    "key": "future",
                    "type": "future-widget",
                    "unknown": {"secret": "PRIVATE_FUTURE"},
                },
            ],
        )
        _, _, _, _, client, reader, requests = await setup(values=values)
        async with client:
            result = await reader.read(
                NATIVE, ticket=reader._window.begin_session(NATIVE)
            )
        text = result.payload.decode()
        assert "PRIVATE" not in text and "private.invalid" not in text
        assert "fields" not in text and "resources" not in text and "secret" not in text
        assert requests == list(PATHS)  # Never fetch external URLs.

    asyncio.run(run())


def test_empty_native_string_values_and_unknown_fields_remain_read_only():
    async def run():
        values = responses()
        values[0]["data"][0].update(action="", resources=["", "line1\nline2"])
        values[1]["data"][0].update(title="", fields=[{"key": "", "type": "future"}])
        _, _, _, window, client, reader, _ = await setup(values=values)
        async with client:
            result = await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        assert len(result.notices()) == 2

    asyncio.run(run())


def test_empty_pending_and_repeated_reads_have_stable_identity():
    async def run():
        values = responses()
        _, _, _, window, client, reader, _ = await setup(values=values)
        async with client:
            ticket = window.begin_session(NATIVE)
            first = await reader.read(NATIVE, ticket=ticket)
            second = await reader.read(NATIVE, ticket=ticket)
            assert first.payload == second.payload
            values[:] = [{"data": []}, {"data": []}]
            empty = await reader.read(NATIVE, ticket=ticket)
        assert empty.notices() == []
        assert empty.permission_count == empty.form_count == 0
        assert window.is_current(ticket)

    asyncio.run(run())


def test_tuple_identity_separates_kind_session_and_ambiguous_concatenation():
    keys = [
        pending_notice_id("aa", "form", "frm_x"),
        pending_notice_id("aa", "permission", "frm_x"),
        pending_notice_id("aa:form", "form", "frm_x"),
        pending_notice_id("aa", "form", "form:frm_x"),
        pending_notice_id("new-source-session", "form", "frm_x"),
    ]
    assert len(set(keys)) == len(keys)
    assert keys[0] == pending_notice_id("aa", "form", "frm_x")


@pytest.mark.parametrize("kind", ["other", None, [], 1])
def test_identity_rejects_invalid_kind(kind):
    with pytest.raises(OpenCodeProtocolError):
        pending_notice_id("session", kind, "native")


@pytest.mark.parametrize(
    "index,mutate",
    [
        (0, lambda v: v.update(extra=True)),
        (1, lambda v: v.update(data={})),
        (0, lambda v: v["data"].append(None)),
        (1, lambda v: v["data"].append(copy.deepcopy(v["data"][0]))),
        (0, lambda v: v["data"].append(copy.deepcopy(v["data"][0]))),
        (0, lambda v: v["data"][0].update(sessionID="ses_other")),
        (1, lambda v: v["data"][0].update(sessionID="global")),
        (0, lambda v: v["data"][0].update(id="frm_wrong")),
        (1, lambda v: v["data"][0].update(id="per_wrong")),
        (0, lambda v: v["data"][0].update(id="per_" + "x" * 512)),
        (1, lambda v: v["data"][0].update(id="frm_\nprivate")),
        (0, lambda v: v["data"][0].pop("action")),
        (0, lambda v: v["data"][0].update(action=4)),
        (0, lambda v: v["data"][0].update(resources="path")),
        (0, lambda v: v["data"][0].update(resources=[4])),
        (1, lambda v: v["data"][0].pop("title")),
        (1, lambda v: v["data"][0].update(title=4)),
        (1, lambda v: v["data"][0].update(fields=[])),
        (1, lambda v: v["data"][0].update(fields={})),
        (1, lambda v: v["data"][0].update(fields=[None])),
        (1, lambda v: v["data"][0].update(fields=[{"type": "string"}])),
        (1, lambda v: v["data"][0].update(fields=[{"key": "x"}])),
        (1, lambda v: v["data"][0].update(fields=[{"key": 5, "type": "string"}])),
        (1, lambda v: v["data"][0].update(fields=[{"key": "x", "type": []}])),
        (1, lambda v: v["data"][0].update(fields=[{"key": "x", "type": "string"}] * 2)),
        (0, lambda v: v["data"][0].update(action="中" * 10923)),
        (1, lambda v: v["data"][0].update(title="x" * 32769)),
        (0, lambda v: v["data"][0].update(resources=[""] * 8193)),
    ],
)
def test_bad_basic_shape_or_tail_refuses_whole_result(index, mutate):
    async def run():
        values = responses()
        mutate(values[index])
        kv, _, _, window, client, reader, requests = await setup(values=values)
        original = copy.deepcopy(kv.values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        assert requests == list(PATHS[: index + 1])
        assert kv.values == original and window.dirty_sessions == (NATIVE,)

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 512, 513])
def test_combined_notice_ceiling_not_per_type_only(count):
    async def run():
        values = responses()
        p, f = (copy.deepcopy(v["data"][0]) for v in values)
        permissions = count // 2
        values[0]["data"] = [{**p, "id": f"per_{i}"} for i in range(permissions)]
        values[1]["data"] = [
            {**f, "id": f"frm_{i}"} for i in range(count - permissions)
        ]
        _, _, _, window, client, reader, _ = await setup(values=values)
        async with client:
            ticket = window.begin_session(NATIVE)
            if count > 512:
                with pytest.raises(OpenCodeProtocolError):
                    await reader.read(NATIVE, ticket=ticket)
            else:
                result = await reader.read(NATIVE, ticket=ticket)
                assert len(result.notices()) == count
                assert len(result.payload) <= module.MAX_PENDING_BYTES

    asyncio.run(run())


def test_combined_component_budget_is_shared_between_gets():
    async def run():
        values = responses()
        values[0]["data"][0]["resources"] = [""] * 8192
        _, _, _, window, client, reader, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))

    asyncio.run(run())


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    "change", ["event", "disconnect", "source", "endpoint", "budget"]
)
def test_each_http_await_rechecks_original_fences_before_projecting(index, change):
    async def run():
        reader = None

        async def hook(i, identity, window):
            if i != index:
                return
            if change == "event":
                window.append({"type": "changed", "data": {}}, session_id=NATIVE)
            elif change == "disconnect":
                window.close()
            elif change == "source":
                identity.fence()
            elif change == "endpoint":
                reader._client._endpoint = OpenCodeEndpoint("http://127.0.0.1:43211")
            else:
                reader._client.limits = replace(
                    reader._client.limits, max_json_bytes=8 * 1024 * 1024 + 1
                )

        values = responses()
        values[index] = {"invalid": "must fail fence first, not projection"}
        _, _, _, window, client, reader, requests = await setup(
            values=values, hook=hook
        )
        error = (
            ValueError
            if change == "budget"
            else SourceIdentityError
            if change in {"source", "endpoint"}
            else OpenCodeCalibrationChanged
        )
        async with client:
            with pytest.raises(error):
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        assert requests == list(PATHS[: index + 1])

    asyncio.run(run())


@pytest.mark.parametrize(
    "ticket_kind", ["other_session", "copied", "inventory", "none", "old"]
)
def test_invalid_original_ticket_makes_no_request(ticket_kind):
    async def run():
        _, _, _, window, client, reader, requests = await setup()
        ticket = window.begin_session(NATIVE)
        if ticket_kind == "other_session":
            ticket = window.begin_session("ses_other")
        elif ticket_kind == "copied":
            ticket = replace(ticket)
        elif ticket_kind == "inventory":
            ticket = window.begin_inventory()
        elif ticket_kind == "none":
            ticket = None
        else:
            window.begin_session(NATIVE)
        async with client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await reader.read(NATIVE, ticket=ticket)
        assert requests == []

    asyncio.run(run())


def test_final_yield_invalidates_result(monkeypatch):
    async def run():
        _, _, _, window, client, reader, _ = await setup()

        async def sleep(_):
            window.require_runtime_reconcile()

        monkeypatch.setattr(module.asyncio, "sleep", sleep)
        async with client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))

    asyncio.run(run())


def test_response_and_public_payload_byte_limits(monkeypatch):
    async def run():
        _, _, _, window, client, reader, _ = await setup(
            limits=OpenCodeClientLimits(max_json_bytes=32)
        )
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        _, _, _, window, client, reader, _ = await setup()
        monkeypatch.setattr(module, "MAX_PENDING_BYTES", 1)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        client = OpenCodeClient(
            OpenCodeEndpoint("http://127.0.0.1:43210"),
            limits=OpenCodeClientLimits(max_json_bytes=8 * 1024 * 1024 + 1),
        )
        try:
            with pytest.raises(ValueError):
                PendingNoticeReader(
                    client=client,
                    identity=reader._identity,
                    source=reader._source,
                    window=window,
                    runtime_id="rti_fixture",
                )
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("failure", ["cancel", "network", "http"])
def test_errors_are_safe_and_cancellation_propagates(index, failure):
    async def run():
        async def hook(i, _identity, _window):
            if i == index and failure == "cancel":
                raise asyncio.CancelledError()
            if i == index and failure == "network":
                raise httpx.ConnectError("PRIVATE_CREDENTIAL_URL")

        values = responses()
        if failure == "http":
            values[index] = httpx.Response(403, json={"secret": "PRIVATE_BODY"})
        kv, _, _, window, client, reader, requests = await setup(
            values=values, hook=hook
        )
        original = copy.deepcopy(kv.values)
        error = {
            "cancel": asyncio.CancelledError,
            "network": OpenCodeTransportError,
            "http": OpenCodeHTTPError,
        }[failure]
        async with client:
            with pytest.raises(error) as caught:
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        if failure != "cancel":
            assert "PRIVATE" not in str(caught.value) + repr(caught.value)
            assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert requests == list(PATHS[: index + 1])
        assert not client._responses and kv.values == original

    asyncio.run(run())


def test_permission_raw_released_before_form_get_and_no_raw_retained(monkeypatch):
    class Tracked(dict):
        pass

    refs = []
    decode = client_module.decode_json

    def tracked(raw):
        value = Tracked(decode(raw))
        refs.append(weakref.ref(value))
        return value

    async def run():
        async def hook(index, _identity, _window):
            if index == 1:
                gc.collect()
                assert len(refs) == 1 and refs[0]() is None

        _, _, _, window, client, reader, _ = await setup(hook=hook)
        monkeypatch.setattr(client_module, "decode_json", tracked)
        async with client:
            result = await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        gc.collect()
        assert len(refs) == 2 and all(ref() is None for ref in refs)
        assert len(result.notices()) == 2 and not client._responses

    asyncio.run(run())


def test_combined_limit_refuses_form_before_constructing_extra_notices(monkeypatch):
    async def run():
        values = responses()
        permission = values[0]["data"][0]
        values[0]["data"] = [{**permission, "id": f"per_{i}"} for i in range(512)]
        calls = []
        encode = module.pending_notice_id

        def count(*args):
            calls.append(args[1])
            return encode(*args)

        monkeypatch.setattr(module, "pending_notice_id", count)
        _, _, _, window, client, reader, _ = await setup(values=values)
        async with client:
            with pytest.raises(OpenCodeProtocolError):
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
        assert calls == ["permission"] * 512

    asyncio.run(run())


@pytest.mark.parametrize("close_error", [httpx.CloseError, RuntimeError])
@pytest.mark.parametrize(
    "primary", ["cancel", "protocol", "status", "media", "network", "timeout", "normal"]
)
def test_rest_cleanup_preserves_primary_and_never_leaks_private_errors(
    close_error, primary
):
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            if primary == "cancel":
                raise asyncio.CancelledError()
            if primary == "network":
                raise httpx.ReadError("PRIVATE_NETWORK_CREDENTIAL")
            if primary == "timeout":
                raise httpx.ReadTimeout("PRIVATE_TIMEOUT_CREDENTIAL")
            yield b'{"data":[]}'

        async def aclose(self):
            self.closed = True
            raise close_error("PRIVATE_CLOSE_CREDENTIAL")

    async def run():
        stream = Stream()
        response = httpx.Response(
            401 if primary == "status" else 200,
            headers={
                "content-type": "text/plain"
                if primary == "media"
                else "application/json"
            },
            stream=stream,
        )
        _, _, _, window, client, reader, requests = await setup(
            values=[response, {"data": []}],
            limits=OpenCodeClientLimits(max_json_bytes=1)
            if primary == "protocol"
            else None,
        )
        error = (
            asyncio.CancelledError
            if primary == "cancel"
            else OpenCodeProtocolError
            if primary in {"protocol", "media"}
            else OpenCodeHTTPError
            if primary == "status"
            else OpenCodeTransportError
        )
        async with client:
            with pytest.raises(error) as caught:
                await reader.read(NATIVE, ticket=window.begin_session(NATIVE))
            assert stream.closed and not client._responses
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert "PRIVATE" not in str(caught.value) + repr(caught.value)
        assert requests == [PATHS[0]]

    asyncio.run(run())


def test_actual_task_cancel_survives_rest_cleanup_failure():
    async def run():
        entered = asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                entered.set()
                await asyncio.Event().wait()
                yield b"unused"

            async def aclose(self):
                self.closed = True
                raise RuntimeError("PRIVATE_CLOSE_CREDENTIAL")

        stream = Stream()
        response = httpx.Response(
            200, headers={"content-type": "application/json"}, stream=stream
        )
        _, _, _, window, client, reader, _ = await setup(
            values=[response, {"data": []}]
        )
        async with client:
            task = asyncio.create_task(
                reader.read(NATIVE, ticket=window.begin_session(NATIVE))
            )
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled() and stream.closed and not client._responses

    asyncio.run(run())
