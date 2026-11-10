"""Offline OpenCode HTTP/SSE scripts; never open a socket or run a native process."""

from __future__ import annotations

import copy
import json
from collections import deque
from collections.abc import AsyncIterator, Iterable
from typing import Any

import httpx


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: Iterable[bytes], *, disconnect: bool = False) -> None:
        self.chunks = tuple(chunks)
        self.disconnect = disconnect
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk
        if self.disconnect:
            raise httpx.ReadError("Synthetic SSE disconnect")

    async def aclose(self) -> None:
        self.closed = True


class ScriptedOpenCodeTransport(httpx.AsyncBaseTransport):
    """An ordered script that fails on extra, changed, or out-of-order requests.

    A MockTransport is deliberately injected instead of binding a local server.
    Test URLs must use opencode.invalid; even an accidental request cannot reach
    the user's service. Body comparison preserves the difference between 0/false.
    """

    def __init__(self, steps: Iterable[dict[str, Any]]) -> None:
        self.steps = deque(copy.deepcopy(tuple(steps)))
        self.requests: list[httpx.Request] = []
        self.streams: list[ChunkStream] = []
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert not self.closed, "Transport is closed"
        assert request.url.host == "opencode.invalid", (
            "Only synthetic endpoints are permitted"
        )
        assert self.steps, f"Unexpected request: {request.method} {request.url.path}"
        step = self.steps.popleft()
        expected = step["request"]
        self.requests.append(request)
        assert request.method == expected["method"]
        assert request.url.path == expected["path"]
        assert sorted(request.url.params.multi_items()) == sorted(
            expected.get("query", {}).items()
        )
        if "json" in expected:
            actual = json.loads(await request.aread())
            assert json.dumps(actual, sort_keys=True, allow_nan=False) == json.dumps(
                expected["json"], sort_keys=True, allow_nan=False
            )
        else:
            assert not await request.aread(), "Request must not have a body"
        if step.get("raise") == "timeout":
            raise httpx.ReadTimeout(
                "Synthetic admission outcome unknown", request=request
            )
        response = step["response"]
        if "chunks" in response:
            stream = ChunkStream(
                response["chunks"], disconnect=response.get("disconnect", False)
            )
            self.streams.append(stream)
            return httpx.Response(
                response["status"],
                headers={"content-type": "text/event-stream"},
                stream=stream,
                request=request,
            )
        if "json" in response:
            return httpx.Response(
                response["status"], json=response["json"], request=request
            )
        return httpx.Response(response["status"], request=request)

    def assert_finished(self) -> None:
        assert not self.steps, f"{len(self.steps)} scripted requests were not made"

    async def aclose(self) -> None:
        for stream in self.streams:
            await stream.aclose()
        self.closed = True


def sse_bytes(events: Iterable[dict[str, Any]]) -> bytes:
    """Frame native event JSON, not a Codex-style method/params wrapper."""
    return b"".join(
        (
            "event: message\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        ).encode("utf-8")
        for event in events
    )
