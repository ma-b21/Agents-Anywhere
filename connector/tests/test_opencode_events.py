from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest

from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import (
    OpenCodeProtocolError,
    OpenCodeStreamEnded,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.events import parse_events

ENDPOINT = OpenCodeEndpoint("http://127.0.0.1:43210")
EVENTS = json.loads(
    (
        Path(__file__).parent / "fixtures" / "opencode" / "2.2.5" / "events.json"
    ).read_text(encoding="utf-8")
)


async def chunks(*values):
    for value in values:
        yield value


def frame(value, newline="\n"):
    return (
        "event: message"
        + newline
        + "data: "
        + json.dumps(value, ensure_ascii=False)
        + newline * 2
    ).encode()


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_native_fixture_events_parse_one_byte_at_a_time_without_replay(newline):
    async def run():
        wire = b"".join(frame(event, newline) for event in EVENTS)
        received = []
        with pytest.raises(OpenCodeStreamEnded) as caught:
            async for value in parse_events(chunks(*(bytes([byte]) for byte in wire))):
                received.append(value)
        assert caught.value.reconcile_required
        assert received == EVENTS

    asyncio.run(run())


def test_comment_bom_multiple_data_lines_unknown_fields_and_unknown_native_type():
    async def run():
        wire = b'\xef\xbb\xbf: heartbeat\r\nid: ignored-native-not-replay\nretry: 1\nunknown: ignored\nevent: future.event\ndata: {"type":"future.unknown",\r\ndata: "data":{"text":"ok"}}\r\n\r\n'
        received = []
        with pytest.raises(OpenCodeStreamEnded):
            async for value in parse_events(chunks(wire)):
                received.append(value)
        assert received == [{"type": "future.unknown", "data": {"text": "ok"}}]

    asyncio.run(run())


@pytest.mark.parametrize(
    "wire",
    [
        b'data: {"private-prompt":\n\n',
        b'data: {"type":"x","data":NaN}\n\n',
        b'data: {"type":"x","data":{},"type":"y"}\n\n',
        b"data: []\n\n",
        b'data: {"data":{}}\n\n',
        b'data: {"type":"x"}\n\n',
        b'data: {"type":"x","data":"\\ud800"}\n\n',
        b": invalid \xff\n\n",
        b'data: {"type":"x","data":"\xff"}\n\n',
        b": invalid \xe4",
    ],
)
def test_invalid_frames_require_reconcile_without_sensitive_context(wire):
    async def run():
        with pytest.raises(OpenCodeProtocolError) as caught:
            async for _value in parse_events(chunks(wire)):
                pass
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert "private-prompt" not in repr(caught.value)

    asyncio.run(run())


@pytest.mark.parametrize(
    "wire",
    [
        b"",
        b": heartbeat\n\n",
        b'data: {"type":"x","data":{}}',
        b'data: {"type":"x","data":{}}\n',
    ],
)
def test_eof_never_emits_partial_event_or_claims_resumable_position(wire):
    async def run():
        received = []
        with pytest.raises(OpenCodeStreamEnded):
            async for event in parse_events(chunks(wire)):
                received.append(event)
        assert received == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "wire", [b":" + b"x" * 100, b"data: " + b"x" * 100, b": x\r\n" * 30]
)
def test_frame_budget_counts_comments_partial_lines_and_crlf_bytes(wire):
    async def run():
        with pytest.raises(OpenCodeProtocolError):
            async for _event in parse_events(chunks(wire), max_event_bytes=64):
                pass

    asyncio.run(run())


class EventStream(httpx.AsyncByteStream):
    def __init__(self, *, pause=False, error=None):
        self.closed = False
        self.pause = pause
        self.error = error
        self.waiting = asyncio.Event()

    async def __aiter__(self):
        yield frame(copy.deepcopy(EVENTS[0]))
        if self.pause:
            self.waiting.set()
            await asyncio.Event().wait()
        if self.error:
            raise self.error("private-password")

    async def aclose(self):
        self.closed = True


def test_client_events_no_last_event_id_and_eof_closes_response():
    async def run():
        stream = EventStream()

        async def handle(request):
            assert request.method == "GET" and request.url.path == "/api/event"
            assert request.headers["accept"] == "text/event-stream"
            assert "last-event-id" not in request.headers
            assert request.extensions["timeout"]["read"] == 90.0
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                stream=stream,
            )

        received = []
        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(handle)
        ) as client:
            with pytest.raises(OpenCodeStreamEnded):
                async for event in client.events():
                    received.append(event)
            assert not client._responses
        assert stream.closed and received == [EVENTS[0]]

    asyncio.run(run())


def test_cancelled_event_consumer_closes_stream_immediately():
    async def run():
        stream = EventStream(pause=True)
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=stream
                )
            ),
        ) as client:

            async def consume():
                async for _event in client.events():
                    pass

            task = asyncio.create_task(consume())
            await asyncio.wait_for(stream.waiting.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert stream.closed and not client._responses

    asyncio.run(run())


def test_explicit_generator_close_and_client_close_reclaim_paused_stream():
    async def run():
        stream = EventStream(pause=True)
        client = OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=stream
                )
            ),
        )
        iterator = client.events()
        assert await anext(iterator) == EVENTS[0]
        assert not stream.closed
        await client.aclose()
        assert stream.closed
        await iterator.aclose()
        assert not client._responses

    asyncio.run(run())


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ReadError])
def test_sse_network_failure_strips_original_error_and_reclaims_connection(error):
    async def run():
        stream = EventStream(error=error)
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=stream
                )
            ),
        ) as client:
            with pytest.raises(OpenCodeTransportError) as caught:
                async for _event in client.events():
                    pass
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert "private" not in repr(caught.value)
        assert stream.closed

    asyncio.run(run())


def test_sse_limit_and_invalid_frame_close_actual_http_response():
    async def run():
        stream = EventStream()
        async with OpenCodeClient(
            ENDPOINT,
            limits=OpenCodeClientLimits(max_event_bytes=8),
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=stream
                )
            ),
        ) as client:
            with pytest.raises(OpenCodeProtocolError):
                async for _event in client.events():
                    pass
        assert stream.closed

    asyncio.run(run())


@pytest.mark.parametrize("error_type", [httpx.ReadError, OSError])
def test_client_close_failure_still_closes_http_pool_and_strips_private_chain(
    error_type,
):
    async def run():
        class BadClose(EventStream):
            async def aclose(self):
                self.closed = True
                raise error_type("private-close-secret")

        stream = BadClose(pause=True)
        client = OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=stream
                )
            ),
        )
        iterator = client.events()
        assert await anext(iterator) == EVENTS[0]
        with pytest.raises(OpenCodeTransportError) as caught:
            await client.aclose()
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert "private" not in repr(caught.value)
        assert client._http.is_closed and not client._responses
        await client.aclose()
        await iterator.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("error_type", [httpx.ReadError, OSError])
def test_client_pool_close_failure_has_no_private_error_chain(error_type):
    async def run():
        class BadCloseTransport(httpx.MockTransport):
            closed = False

            async def aclose(self):
                self.closed = True
                raise error_type("private-pool-close-secret")

        transport = BadCloseTransport(lambda _: httpx.Response(200, json={}))
        client = OpenCodeClient(ENDPOINT, transport=transport)
        with pytest.raises(OpenCodeTransportError) as caught:
            await client.aclose()
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert "private" not in repr(caught.value)
        assert transport.closed and client._http.is_closed and not client._responses
        await client.aclose()

    asyncio.run(run())
