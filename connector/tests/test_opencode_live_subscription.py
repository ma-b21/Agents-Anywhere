from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_opencode_identity import TARGET, MemoryKV, admitted

from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeStreamEnded,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.live_subscription import LiveEventSubscriber
from connector.runtimes.opencode.window import LiveEventWindow, WindowLimits

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures/opencode/2.2.5/events.json").read_text(
        encoding="utf-8"
    )
)
CONNECTED = {"type": "server.connected", "data": {}}


def event(kind="session.text.delta", hint="ses_one"):
    return {"type": kind, "data": {"sessionID": hint, "delta": "synthetic"}}


def frame(value):
    return b"data: " + json.dumps(value, ensure_ascii=False).encode() + b"\n\n"


class ControlledStream(httpx.AsyncByteStream):
    def __init__(self):
        self.queue = asyncio.Queue()
        self.reads = 0
        self.closed = False
        self.hook = None

    async def __aiter__(self):
        while True:
            value = await self.queue.get()
            if self.hook:
                self.hook()
            if value is None:
                return
            if isinstance(value, Exception):
                raise value
            self.reads += 1
            yield value

    async def aclose(self):
        self.closed = True


async def setup(*, window_limits=None):
    kv = MemoryKV()
    identity, source, _ = await admitted(kv)
    s = SimpleNamespace(
        kv=kv,
        identity=identity,
        source=source,
        window=LiveEventWindow(window_limits),
        lock=asyncio.Lock(),
        stream=ControlledStream(),
        requested=asyncio.Event(),
        headers=asyncio.Event(),
        status=200,
        media="text/event-stream",
        requests=0,
    )
    s.headers.set()

    async def handle(request):
        assert request.method == "GET" and request.url.path == "/api/event"
        assert not request.url.query and not await request.aread()
        assert "Last-Event-ID" not in request.headers
        s.requests += 1
        s.requested.set()
        await s.headers.wait()
        return httpx.Response(
            s.status, headers={"content-type": s.media}, stream=s.stream
        )

    s.client = OpenCodeClient(
        OpenCodeEndpoint(TARGET.connection_generation[2]),
        transport=httpx.MockTransport(handle),
    )
    s.subscriber = make_subscriber(s)
    return s


def make_subscriber(s, **overrides):
    return LiveEventSubscriber(
        **{
            "client": s.client,
            "identity": s.identity,
            "source": s.source,
            "window": s.window,
            "subscription_lock": s.lock,
            **overrides,
        }
    )


async def until(predicate):
    for _ in range(1000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("Synthetic subscription did not reach expected state")


async def send(s, value):
    before = s.stream.reads
    s.stream.queue.put_nowait(value if isinstance(value, bytes) else frame(value))
    await until(lambda: s.stream.reads > before)
    await asyncio.sleep(0)


@asynccontextmanager
async def running(s):
    task = asyncio.create_task(s.subscriber.run())
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await s.client.aclose()


def assert_closed(s):
    assert not s.window.connected and not s.lock.locked()
    assert s.window.runtime_dirty and s.window.buffered_events == 0
    assert s.window.buffered_bytes == s.window.ticket_count == 0
    assert not s.client._responses and s.stream.closed
    assert not s.client._closed  # The subscriber does not own the entire client.


def test_http_headers_are_the_ready_boundary_and_first_connected_keeps_ticket():
    async def run():
        s = await setup()
        s.headers.clear()
        s.window.open()
        old = s.window.begin_session("ses_one")
        async with running(s) as task:
            await asyncio.wait_for(s.requested.wait(), 5)
            assert not s.window.connected and not s.window.is_current(old)
            s.headers.set()
            await until(lambda: s.window.connected)
            ticket = s.window.begin_session("ses_one")
            await send(s, CONNECTED)
            assert s.window.is_current(ticket) and s.window.buffered_events == 0
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert_closed(s)
            assert s.requests == 1

    asyncio.run(run())


def test_pinned_fixture_scoped_events_distinguish_durable_and_ephemeral():
    async def run():
        s = await setup()
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, FIXTURE[0])
            for value in FIXTURE[1:11]:
                one = s.window.begin_session("ses_fixture_a")
                other = s.window.begin_session("ses_other")
                inventory = s.window.begin_inventory()
                await send(s, value)
                ephemeral = value["type"] == "session.text.delta"
                assert s.window.is_current(one) is ephemeral
                assert s.window.is_current(other)
                assert s.window.is_current(inventory) is ephemeral
                queued = s.window.pop()
                assert queued.ephemeral is ephemeral
                assert queued.session_id == "ses_fixture_a" and queued.decode() == value
                assert s.window.buffered_bytes == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind",
    [
        "session.step.streamed",
        "session.usage.updated",
        "session.execution.succeeded",
        "session.instructions.updated",
    ],
)
def test_native_turn_events_only_invalidate_the_named_session(kind):
    async def run():
        s = await setup()
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            one = s.window.begin_session("ses_one")
            other = s.window.begin_session("ses_other")
            inventory = s.window.begin_inventory()
            epoch = s.window.epoch
            await send(s, {"type": kind, "data": {"sessionID": "ses_one"}})
            queued = s.window.pop()
            assert queued.session_id == "ses_one" and not queued.ephemeral
            assert not s.window.is_current(one)
            assert not s.window.is_current(inventory)
            assert s.window.is_current(other) and s.window.epoch == epoch
            await send(s, event(kind, hint="ses_bad/path"))
            assert not s.window.is_current(other)
            assert s.window.pop().session_id is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "value",
    [
        event("session.text.future"),
        event("rpc.plugin.event"),
        event("form.replied"),
        copy.deepcopy(FIXTURE[11]),
        {
            "type": "session.text.delta",
            "data": {"sessionID": "global"},
            "durable": {"aggregateID": "ses_one"},
        },
        {"type": "session.text.delta", "data": {"sessionID": "ses_中文"}},
        {"type": "session.text.delta", "data": {"sessionID": "ses_" + "a" * 255}},
        {"type": "session.text.delta", "data": {"sessionID": "ses_a/../b"}},
        {"type": "session.text.delta", "data": {}},
        {"type": "session.text.delta", "data": []},
        {
            "type": "unknown",
            "data": {"sessionID": "ses_one"},
            "location": {"directory": "ses_one"},
        },
    ],
)
def test_unknown_or_bad_hint_is_global_and_never_uses_durable_or_location(value):
    async def run():
        s = await setup()
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            one, other = (
                s.window.begin_session("ses_one"),
                s.window.begin_session("ses_other"),
            )
            await send(s, value)
            assert not s.window.is_current(one) and not s.window.is_current(other)
            queued = s.window.pop()
            assert queued.session_id is None and queued.decode() == value

    asyncio.run(run())


def test_duplicate_connected_rebases_without_reopening_or_certifying_read():
    async def run():
        s = await setup()
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            ticket = s.window.begin_session("ses_one")
            epoch = s.window.epoch
            await send(s, CONNECTED)
            assert s.window.connected and s.window.epoch == epoch + 1
            assert not s.window.is_current(ticket)
            assert s.window.buffered_events == 0 and s.window.runtime_dirty
            await send(s, event())
            assert s.window.pop().session_id == "ses_one"

    asyncio.run(run())


@pytest.mark.parametrize(
    "value",
    [
        event(),
        {"type": "server.connected", "data": {"extra": True}},
        {"type": "server.connected", "data": []},
    ],
)
def test_invalid_first_frame_closes_window_and_stream(value):
    async def run():
        s = await setup()
        s.stream.queue.put_nowait(frame(value))
        async with running(s) as task:
            with pytest.raises(OpenCodeProtocolError):
                await task
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind,error",
    [
        ("eof", OpenCodeStreamEnded),
        ("json", OpenCodeProtocolError),
        ("network", OpenCodeTransportError),
        ("timeout", OpenCodeTransportError),
    ],
)
def test_stream_failures_close_and_invalidate_without_retry_or_echo(kind, error):
    async def run():
        s = await setup()
        async with running(s) as task:
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            ticket = s.window.begin_session("ses_one")
            value = {
                "eof": None,
                "json": b'data: {"private-prompt":broken}\n\n',
                "network": httpx.ReadError("private-credential"),
                "timeout": httpx.ReadTimeout("private-timeout"),
            }[kind]
            s.stream.queue.put_nowait(value)
            with pytest.raises(error) as caught:
                await task
            assert "private" not in repr(caught.value)
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert not s.window.is_current(ticket) and s.requests == 1
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,media,error",
    [
        (401, "text/event-stream", OpenCodeHTTPError),
        (302, "text/event-stream", OpenCodeHTTPError),
        (200, "application/json", OpenCodeProtocolError),
    ],
)
def test_invalid_headers_never_open_window_or_consume_error_body(status, media, error):
    async def run():
        s = await setup()
        s.status, s.media = status, media
        s.stream.queue.put_nowait(b"private-error-body")
        async with running(s) as task:
            with pytest.raises(error):
                await task
            assert s.stream.reads == 0
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize("where", ["before_event", "event", "yield"])
def test_source_fence_at_boundaries_never_authorizes_old_events(where, monkeypatch):
    async def run():
        s = await setup()
        async with running(s) as task:
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            if where == "event":
                s.stream.hook = s.identity.fence
                s.stream.queue.put_nowait(frame(event()))
            elif where == "yield":
                original = s.window.admit

                def admit(*args, **kwargs):
                    value = original(*args, **kwargs)
                    s.identity.fence()
                    return value

                monkeypatch.setattr(s.window, "admit", admit)
                s.stream.queue.put_nowait(frame(event()))
            else:
                s.identity.fence()
                s.stream.queue.put_nowait(frame(event()))
            with pytest.raises(SourceIdentityError):
                await task
            assert_closed(s)

    asyncio.run(run())


def test_source_changes_while_handshake_pending_never_open_window():
    async def run():
        s = await setup()
        s.headers.clear()
        async with running(s) as task:
            await asyncio.wait_for(s.requested.wait(), 5)
            s.identity.fence()
            s.headers.set()
            with pytest.raises(SourceIdentityError):
                await task
            assert_closed(s)
            assert s.stream.reads == 0

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["endpoint", "budget"])
def test_endpoint_or_budget_change_after_event_read_is_rejected(kind):
    async def run():
        s = await setup()

        def mutate():
            if kind == "endpoint":
                s.client._endpoint = OpenCodeEndpoint("http://127.0.0.1:43211")
            else:
                s.client.limits = replace(
                    s.client.limits, max_event_bytes=2 * 1024 * 1024 + 1
                )

        async with running(s) as task:
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            s.stream.hook = mutate
            s.stream.queue.put_nowait(frame(event()))
            with pytest.raises(
                OpenCodeProtocolError if kind == "endpoint" else ValueError
            ):
                await task
            assert_closed(s)

    asyncio.run(run())


def test_widened_budget_rejected_before_window_ownership_or_network():
    async def run():
        s = await setup()
        async with s.client:
            s.client.limits = replace(
                s.client.limits, max_event_bytes=2 * 1024 * 1024 + 1
            )
            with pytest.raises(ValueError, match="budget"):
                make_subscriber(s)
            s.window.open()
            ticket = s.window.begin_session("ses_one")
            with pytest.raises(ValueError, match="budget"):
                await s.subscriber.run()
            assert s.window.is_current(ticket) and s.requests == 0
            assert not s.lock.locked()

    asyncio.run(run())


def test_respects_smaller_client_event_budget_and_closes_oversized_frame():
    async def run():
        s = await setup()
        s.client.limits = replace(s.client.limits, max_event_bytes=128)
        s.subscriber = make_subscriber(s)
        s.stream.queue.put_nowait(
            frame(CONNECTED) + frame(event(hint="ses_" + "x" * 200))
        )
        async with running(s) as task:
            with pytest.raises(OpenCodeProtocolError):
                await task
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize("where", ["headers", "stream"])
def test_cancellation_closes_owned_resources_without_closing_client(where):
    async def run():
        s = await setup()
        if where == "headers":
            s.headers.clear()
        async with running(s) as task:
            await asyncio.wait_for(s.requested.wait(), 5)
            if where == "stream":
                await until(lambda: s.window.connected)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not s.window.connected and not s.lock.locked()
            assert not s.client._closed and not s.client._responses
            if where == "stream":
                assert s.stream.closed

    asyncio.run(run())


def test_cancelled_shared_lock_waiter_does_not_close_active_subscriber():
    async def run():
        s = await setup()
        other = make_subscriber(s)
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            ticket = s.window.begin_session("ses_one")
            waiter = asyncio.create_task(other.run())
            await asyncio.sleep(0)
            assert s.requests == 1
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert s.window.is_current(ticket) and not s.stream.closed
            assert s.lock.locked()

    asyncio.run(run())


def test_overflow_requires_rebase_but_does_not_accumulate_unbounded_events():
    async def run():
        s = await setup(window_limits=WindowLimits(max_events=1))
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            await send(s, event())
            ticket = s.window.begin_session("ses_one")
            await send(s, event())
            assert not s.window.is_current(ticket)
            assert s.window.runtime_dirty and s.window.buffered_events == 0
            assert s.window.connected and s.window.buffered_bytes == 0
            await send(s, event())
            assert s.window.buffered_events == 1

    asyncio.run(run())


@pytest.mark.parametrize("api", ["context", "legacy"])
def test_direct_client_subscription_early_close_closes_parser_and_response(api):
    async def run():
        s = await setup()
        s.stream.queue.put_nowait(frame(CONNECTED) + frame(event()))
        async with s.client:
            if api == "context":
                async with s.client.event_subscription() as events:
                    assert await anext(events) == CONNECTED
                    assert not s.stream.closed and len(s.client._responses) == 1
            else:
                events = s.client.events()
                assert await anext(events) == CONNECTED
                await events.aclose()
            assert s.stream.closed and not s.client._responses
            assert not s.client._closed

    asyncio.run(run())


@pytest.mark.parametrize("api", ["context", "legacy"])
@pytest.mark.parametrize("error_type", [httpx.ReadError, httpx.ReadTimeout])
def test_direct_client_event_read_errors_do_not_keep_private_context(api, error_type):
    async def run():
        s = await setup()
        s.stream.queue.put_nowait(error_type("private-native-response"))
        async with s.client:
            with pytest.raises(OpenCodeTransportError) as caught:
                if api == "context":
                    async with s.client.event_subscription() as events:
                        await anext(events)
                else:
                    events = s.client.events()
                    try:
                        await anext(events)
                    finally:
                        await events.aclose()
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert "private" not in repr(caught.value)
            assert s.stream.closed and not s.client._responses

    asyncio.run(run())


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ConnectTimeout])
def test_handshake_network_error_is_sanitized_before_window_ready(error_type):
    async def run():
        s = await setup()

        async def fail(request):
            raise error_type("private-auth", request=request)

        await s.client.aclose()
        s.client = OpenCodeClient(
            OpenCodeEndpoint(TARGET.connection_generation[2], "user", "private-secret"),
            transport=httpx.MockTransport(fail),
        )
        s.subscriber = make_subscriber(s)
        async with running(s) as task:
            with pytest.raises(OpenCodeTransportError) as caught:
                await task
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert not s.window.connected and not s.lock.locked()
            assert not s.client._responses and not s.client._closed

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["source", "budget", "endpoint"])
def test_invalidated_lock_waiter_does_not_mutate_window_before_ownership(kind):
    async def run():
        s = await setup()
        async with s.client:
            await s.lock.acquire()
            s.window.open()
            ticket = s.window.begin_session("ses_one")
            task = asyncio.create_task(s.subscriber.run())
            await asyncio.sleep(0)
            if kind == "source":
                s.identity.fence()
            elif kind == "budget":
                s.client.limits = replace(
                    s.client.limits, max_event_bytes=2 * 1024 * 1024 + 1
                )
            else:
                s.client._endpoint = OpenCodeEndpoint("http://127.0.0.1:43211")
            s.lock.release()
            expected = {
                "budget": ValueError,
                "source": SourceIdentityError,
                "endpoint": OpenCodeProtocolError,
            }[kind]
            with pytest.raises(expected):
                await task
            assert s.window.is_current(ticket) and s.requests == 0
            assert not s.lock.locked()

    asyncio.run(run())


def test_many_frames_in_one_http_chunk_yield_to_cancellation():
    async def run():
        s = await setup()
        s.stream.queue.put_nowait(frame(CONNECTED) + frame(event()) * 100)
        async with running(s) as task:
            await until(lambda: s.window.buffered_events >= 1)
            assert s.window.buffered_events < 100
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert_closed(s)

    asyncio.run(run())


def test_sse_comments_are_not_invented_heartbeat_events_and_owner_rebase_can_continue():
    async def run():
        s = await setup()
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, b": heartbeat\n\n" + frame(CONNECTED))
            ticket = s.window.begin_session("ses_one")
            s.window.require_runtime_reconcile()
            assert not s.window.is_current(ticket)
            await send(s, event())
            assert s.window.connected and s.window.buffered_events == 1
            assert s.window.pop().session_id == "ses_one"

    asyncio.run(run())


@pytest.mark.parametrize("close_error", [httpx.CloseError, RuntimeError])
@pytest.mark.parametrize("primary", ["cancel", "protocol", "normal"])
def test_cleanup_failure_never_masks_cancellation_or_body_error(close_error, primary):
    async def run():
        s = await setup()

        async def fail_close():
            s.stream.closed = True
            raise close_error("private-close-credential")

        s.stream.aclose = fail_close
        if primary == "normal":
            async with s.client:
                with pytest.raises(OpenCodeTransportError) as caught:
                    async with s.client.event_subscription():
                        pass
                assert "private" not in repr(caught.value)
                assert caught.value.__context__ is None
                assert not s.client._responses and s.stream.closed
            return
        async with running(s) as task:
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            if primary == "cancel":
                task.cancel()
                expected = asyncio.CancelledError
            else:
                s.stream.queue.put_nowait(b'data: {"bad":invalid}\n\n')
                expected = OpenCodeProtocolError
            with pytest.raises(expected) as caught:
                await task
            assert "private" not in repr(caught.value)
            assert caught.value.__context__ is None
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize("close_error", [httpx.CloseError, RuntimeError])
@pytest.mark.parametrize("kind", ["status", "media"])
def test_handshake_rejection_survives_private_response_cleanup_error(close_error, kind):
    async def run():
        s = await setup()

        async def fail_close():
            s.stream.closed = True
            raise close_error("private-close-credential")

        s.stream.aclose = fail_close
        if kind == "status":
            s.status = 401
            expected = OpenCodeHTTPError
        else:
            s.media = "application/json"
            expected = OpenCodeProtocolError
        async with running(s) as task:
            with pytest.raises(expected) as caught:
                await task
            assert "private" not in repr(caught.value)
            assert caught.value.__context__ is None
            assert s.stream.reads == 0
            assert_closed(s)

    asyncio.run(run())


def test_wake_callback_only_after_valid_handshake_append_and_final_close():
    async def run():
        s = await setup()
        notices = []
        owned = None

        def notify(kind, native):
            notices.append(
                (
                    kind,
                    native,
                    s.window.connected,
                    s.window.is_current(owned) if owned is not None else None,
                    s.window.buffered_events,
                    s.window.epoch,
                )
            )

        s.subscriber = make_subscriber(s, notify=notify)
        s.headers.clear()
        async with running(s) as task:
            await asyncio.wait_for(s.requested.wait(), 5)
            assert notices == []
            s.headers.set()
            await until(lambda: s.window.connected)
            assert notices == []  # HTTP headers are not the native handshake.
            await send(s, b": heartbeat\n\n")
            assert notices == []
            await send(s, CONNECTED)
            assert notices[0][:5] == ("connected", None, True, None, 0)
            owned = s.window.begin_session("ses_one")
            await send(s, event())
            assert notices[1][:5] == ("changed", "ses_one", True, False, 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert notices[-1][:5] == ("closed", None, False, False, 0)
            assert [row[0] for row in notices] == ["connected", "changed", "closed"]
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["unknown", "bad_hint", "overflow", "duplicate"])
def test_wake_callback_observes_global_fence_or_duplicate_handshake_rebase(kind):
    async def run():
        s = await setup(window_limits=WindowLimits(max_events=1))
        notices = []

        def notify(wake, native):
            notices.append((wake, native, s.window.epoch, s.window.ticket_count))

        s.subscriber = make_subscriber(s, notify=notify)
        async with running(s):
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            if kind == "overflow":
                await send(s, event())
            before = s.window.epoch
            one = s.window.begin_session("ses_one")
            other = s.window.begin_session("ses_other")
            value = {
                "unknown": event("session.plugin.future"),
                "bad_hint": event(hint="ses_bad/path"),
                "overflow": event(),
                "duplicate": CONNECTED,
            }[kind]
            await send(s, value)
            assert not s.window.is_current(one) and not s.window.is_current(other)
            assert notices[-1] == (
                "connected" if kind == "duplicate" else "changed",
                None,
                before + 1,
                0,
            )
            assert s.window.runtime_dirty

    asyncio.run(run())


@pytest.mark.parametrize("value", [event(), {"type": "server.connected", "data": [1]}])
def test_wake_callback_never_connected_for_bad_first_native_frame(value):
    async def run():
        s = await setup()
        notices = []
        s.subscriber = make_subscriber(s, notify=lambda *args: notices.append(args))
        s.stream.queue.put_nowait(frame(value))
        async with running(s) as task:
            with pytest.raises(OpenCodeProtocolError):
                await task
            assert notices == [("closed", None)]
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize("where", ["connected", "changed"])
@pytest.mark.parametrize(
    "bad", ["exception", "false", "true", "number", "object", "coroutine"]
)
def test_wake_callback_failure_is_safe_sync_protocol_error(where, bad):
    async def run():
        s = await setup()
        notices, coroutines, executed = [], [], []

        async def async_wake():
            executed.append(True)

        def notify(kind, native):
            notices.append((kind, native))
            if kind != where:
                return None
            if bad == "exception":
                raise RuntimeError("private-wake-token")
            if bad == "coroutine":
                value = async_wake()
                coroutines.append(value)
                return value
            return {"false": False, "true": True, "number": 1, "object": object()}[bad]

        s.subscriber = make_subscriber(s, notify=notify)
        s.stream.queue.put_nowait(frame(CONNECTED) + frame(event()))
        async with running(s) as task:
            with pytest.raises(OpenCodeProtocolError) as caught:
                await task
            assert "private" not in repr(caught.value)
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert notices[-1] == ("closed", None)
            assert [row[0] for row in notices] == (
                ["connected", "closed"]
                if where == "connected"
                else ["connected", "changed", "closed"]
            )
            assert not executed
            assert all(coro.cr_frame is None for coro in coroutines)
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize("primary", ["cancel", "eof", "protocol", "network", "source"])
@pytest.mark.parametrize("bad", ["exception", "non_none", "coroutine", "cancel"])
def test_closed_wake_failure_cannot_replace_primary_stream_or_source_error(
    primary, bad
):
    async def run():
        s = await setup()
        notices, coroutines = [], []

        async def pending():
            pytest.fail("A wake callback coroutine must never run")

        def notify(kind, native):
            notices.append((kind, native, s.window.connected))
            if kind != "closed":
                return None
            if bad == "exception":
                raise RuntimeError("private-cleanup-wake")
            if bad == "cancel":
                raise asyncio.CancelledError("private-cleanup-cancel")
            if bad == "coroutine":
                value = pending()
                coroutines.append(value)
                return value
            return False

        s.subscriber = make_subscriber(s, notify=notify)
        async with running(s) as task:
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            if primary == "cancel":
                task.cancel()
                expected = asyncio.CancelledError
            elif primary == "source":
                s.identity.fence()
                s.stream.queue.put_nowait(frame(event()))
                expected = SourceIdentityError
            else:
                value, expected = {
                    "eof": (None, OpenCodeStreamEnded),
                    "protocol": (b"data: {invalid}\n\n", OpenCodeProtocolError),
                    "network": (
                        httpx.ReadError("private-native"),
                        OpenCodeTransportError,
                    ),
                }[primary]
                s.stream.queue.put_nowait(value)
            with pytest.raises(expected) as caught:
                await task
            assert "private" not in repr(caught.value)
            assert notices[-1] == ("closed", None, False)
            assert all(coro.cr_frame is None for coro in coroutines)
            assert_closed(s)

    asyncio.run(run())


@pytest.mark.parametrize("bad", ["exception", "non_none", "coroutine"])
def test_closed_wake_failure_is_protocol_error_if_no_primary_error(monkeypatch, bad):
    async def run():
        s = await setup()
        notices, coroutines = [], []

        async def pending():
            pytest.fail("No async wake execution")

        def notify(kind, native):
            notices.append((kind, native, s.window.connected))
            if kind != "closed":
                return None
            if bad == "exception":
                raise RuntimeError("private-cleanup-wake")
            if bad == "coroutine":
                value = pending()
                coroutines.append(value)
                return value
            return 0

        @asynccontextmanager
        async def finite_subscription():
            async def events():
                yield copy.deepcopy(CONNECTED)

            yield events()

        s.subscriber = make_subscriber(s, notify=notify)
        monkeypatch.setattr(s.client, "event_subscription", finite_subscription)
        async with running(s) as task:
            with pytest.raises(OpenCodeProtocolError) as caught:
                await task
            assert "private" not in repr(caught.value)
            assert caught.value.__context__ is None
            assert notices == [("connected", None, True), ("closed", None, False)]
            assert all(coro.cr_frame is None for coro in coroutines)
            assert not s.window.connected and not s.lock.locked()

    asyncio.run(run())


@pytest.mark.parametrize("notify", [False, 1, "callback", object()])
def test_wake_callback_must_be_callable_before_any_window_ownership(notify):
    async def run():
        s = await setup()
        try:
            s.window.open()
            ticket = s.window.begin_session("ses_one")
            with pytest.raises(TypeError, match="callback"):
                make_subscriber(s, notify=notify)
            assert s.window.is_current(ticket) and s.requests == 0
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field",
    [
        "client",
        "identity",
        "source",
        "window",
        "lock",
        "callback",
        "endpoint",
        "limits",
    ],
)
def test_subscriber_original_dependencies_reject_equal_replacements_before_ownership(
    field,
):
    async def run():
        s = await setup()
        notices = []
        s.subscriber = make_subscriber(s, notify=lambda *args: notices.append(args))
        try:
            s.window.open()
            ticket = s.window.begin_session("ses_one")
            if field == "endpoint":
                s.client._endpoint = replace(s.client.endpoint)
            elif field == "limits":
                s.client.limits = replace(s.client.limits)
            else:
                replacement = {
                    "client": object(),
                    "identity": object(),
                    "source": replace(s.source),
                    "window": LiveEventWindow(),
                    "lock": asyncio.Lock(),
                    "callback": lambda *args: notices.append(args),
                }[field]
                setattr(
                    s.subscriber,
                    "_notify_callback" if field == "callback" else f"_{field}",
                    replacement,
                )
            with pytest.raises(OpenCodeProtocolError):
                await s.subscriber.run()
            assert s.window.is_current(ticket) and s.requests == 0
            assert not notices
        finally:
            await s.client.aclose()

    asyncio.run(run())


def test_subscriber_foreign_loop_rejects_before_callback_network_or_window_mutation():
    async def run():
        s = await setup()
        notices = []
        s.subscriber = make_subscriber(s, notify=lambda *args: notices.append(args))
        try:
            s.window.open()
            ticket = s.window.begin_session("ses_one")

            def foreign():
                async def call():
                    with pytest.raises(OpenCodeProtocolError):
                        await s.subscriber.run()

                asyncio.run(call())

            await asyncio.to_thread(foreign)
            assert s.window.is_current(ticket) and s.requests == 0
            assert not notices and not s.lock.locked()
        finally:
            await s.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("field", ["window", "callback"])
def test_dependency_replacement_at_event_await_cleans_original_scope_only(field):
    async def run():
        s = await setup()
        notices, foreign_notices = [], []
        s.subscriber = make_subscriber(s, notify=lambda *args: notices.append(args))
        replacement = LiveEventWindow()
        replacement.open()
        foreign_ticket = replacement.begin_session("ses_foreign")
        async with running(s) as task:
            await until(lambda: s.window.connected)
            await send(s, CONNECTED)
            original_ticket = s.window.begin_session("ses_one")

            def mutate():
                if field == "window":
                    s.subscriber._window = replacement
                else:
                    s.subscriber._notify_callback = lambda *args: (
                        foreign_notices.append(args)
                    )

            s.stream.hook = mutate
            s.stream.queue.put_nowait(frame(event()))
            with pytest.raises(OpenCodeProtocolError):
                await task
            assert not s.window.connected and not s.window.is_current(original_ticket)
            assert replacement.is_current(foreign_ticket)
            assert notices == [("connected", None), ("closed", None)]
            assert foreign_notices == []
            assert_closed(s)

    asyncio.run(run())
