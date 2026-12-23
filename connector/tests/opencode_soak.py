"""Offline OpenCode / Codex load replay. Run explicitly, never in normal pytest.

From connector/ with the project test environment and PYTHONPATH=.:
    python -B tests/opencode_soak.py --scratch <dedicated-scratch-directory>
Uses a new temporary directory inside --scratch. No live native or AA service.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import math
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import psutil
from test_codex_runtime import CodexRuntime, FakeCodexClient, _config
from test_opencode_history_sync import message
from test_opencode_live_subscription import CONNECTED, FIXTURE, frame
from test_opencode_read_sync import close, connect, native, setup
from test_opencode_timeline import tool

from connector.logging import logger
from connector.server.ingest import ConnectorIngestClient
from connector.server.runtime_host import ConnectorRuntimeHost
from connector.server.strict_ingest import ConnectorStrictIngestClient

CLOCK = time.monotonic
SESSIONS = 200
ACTIVE = 10


def emit(**fields):
    print(json.dumps(fields, sort_keys=True), flush=True)


def quantiles(seconds):
    if not seconds:
        return {}
    values = sorted(seconds)
    return {
        "n": len(values),
        "p95_ms": round(values[math.ceil(len(values) * 0.95) - 1] * 1000, 2),
        "max_ms": round(values[-1] * 1000, 2),
    }


def sample(root, phase, service=None):
    gc.collect()
    proc = psutil.Process()
    mem = proc.memory_info()
    out = {
        "phase": phase,
        "private": getattr(mem, "private", None),
        "rss": mem.rss,
        "cpu": round(sum(proc.cpu_times()[:2]), 2),
        "handles": proc.num_handles()
        if hasattr(proc, "num_handles")
        else proc.num_fds(),
        "tasks": len(asyncio.all_tasks()),
        "kv_bytes": sum(p.stat().st_size for p in root.rglob("*") if p.is_file()),
    }
    if service is not None:
        sync = service.sync
        out.update(
            native_responses=len(service.client._responses),
            owners=sync._pool.owner_count,
            workers=sync._pool.worker_count,
            full_pending=len(sync._full_pending),
            state_pending=len(sync._state_pending),
            events=sync._window.buffered_events,
        )
    emit(**out)
    return out


class NativeReplay:
    def __init__(self):
        self.sessions = [native(f"ses_{i}") for i in range(SESSIONS)]
        self.running = {f"ses_{i}": {"type": "running"} for i in range(ACTIVE)}
        self.active = self.running
        self.round = 0
        self.history = [message(f"msg_{i}", "x" * 1024) for i in range(250)]
        part = tool()
        part["state"]["content"][0]["text"] = "t" * (160 * 1024)
        self.history[0]["content"] = [part]
        self.counts = Counter()

    def transition(self):
        self.round += 1
        self.active = {} if self.active else self.running
        self.history[8] = message("msg_8", f"updated {self.round}")
        return "running" if self.active else "error"

    def events(self, native_id):
        for index, item in enumerate(FIXTURE[2:7], 1):
            event = {
                **item,
                "id": f"evt_{native_id}_{self.round}_{index}",
                "data": {
                    **item["data"],
                    "sessionID": native_id,
                    "assistantMessageID": "msg_8",
                },
            }
            if "durable" in event:
                event["durable"] = {
                    **event["durable"],
                    "aggregateID": native_id,
                    "seq": self.round * 5 + index,
                }
            yield frame(event)

    def __call__(self, request):
        path = request.url.path
        if path == "/api/session/active":
            return httpx.Response(200, json={"data": self.active})
        if path == "/api/session":
            rows = self.sessions
        elif path.endswith("/message"):
            rows = (
                self.history
                if path == "/api/session/ses_0/message"
                else self.history[1:9]
            )
        else:
            return None
        self.counts[path] += 1
        params = request.url.params
        index = int(params.get("cursor", 0))
        end = index + int(params["limit"])
        cursor = str(end) if end < len(rows) else None
        return httpx.Response(
            200, json={"data": rows[index:end], "cursor": {"next": cursor}}
        )


class Ingest:
    """Share the HTTP pool between normal Codex fallback and strict OpenCode ACKs."""

    def __init__(self):
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), trust_env=False
        )
        options = ("http://127.0.0.1:1", self.token, lambda: self.client, None)
        self.legacy = ConnectorIngestClient(*options)
        self.strict = ConnectorStrictIngestClient(*options)
        self.counts = Counter()
        self.awaiting = {}
        self.latest = {}
        self.state_ms = []
        self.deltas = []
        self.stops = []
        self.queue_max = 0
        self.batch_max = 0
        self.delta_start = None

    @staticmethod
    async def token(_force):
        return "local-replay"

    async def handle(self, request):
        assert request.url.path.endswith("/connector/ingest")
        items = json.loads(request.content)["notifications"]
        if b"synthetic-secret" in request.content:
            raise AssertionError("Private native tool metadata escaped")
        self.batch_max = max(self.batch_max, len(request.content))
        self.counts["posts"] += 1
        if self.counts["posts"] % 40 == 0:
            await asyncio.sleep(0.03)
        else:
            await asyncio.sleep(0)
        for item in items:
            method = item["method"]
            params = item["params"]
            if params.get("runtime") == "opencode":
                self.counts["opencode"] += 1
                if method == "session.state.updated":
                    session = params["sessionId"]
                    self.latest[session] = params["status"]
                    expected = self.awaiting.get(session)
                    if expected is not None and expected[1] == params["status"]:
                        self.state_ms.append(CLOCK() - expected[0])
                        del self.awaiting[session]
            elif method == "timeline.itemUpsert" and self.delta_start is not None:
                self.deltas.append(CLOCK() - self.delta_start)
                self.delta_start = None
        return httpx.Response(200, json={"accepted": len(items), "rejected": []})

    async def codex(self):
        host = ConnectorRuntimeHost("conn_sync", self.legacy.enqueue, None)
        sdk = FakeCodexClient()
        runtime = CodexRuntime(config=_config(), host=host, client=sdk)
        await runtime.start()
        try:
            turn_number = 0
            while True:
                turn_number += 1
                turn = f"turn_{turn_number}"
                sdk.results["turn/start"]["turn"]["id"] = turn
                await runtime.start_turn("sess_1", "thread_1", "synthetic")
                for tick in range(8):
                    due = CLOCK() + 0.25
                    await asyncio.sleep(0.25)
                    self.delta_start = due
                    await runtime._handle_notification(
                        {
                            "method": "item/agentMessage/delta",
                            "params": {
                                "platformSessionId": "sess_1",
                                "threadId": "thread_1",
                                "turnId": turn,
                                "itemId": f"item_{turn}",
                                "delta": f"x{tick}",
                            },
                        }
                    )
                    self.queue_max = max(
                        self.queue_max, self.legacy._notify_queue.qsize()
                    )
                    async with asyncio.timeout(5):
                        while self.delta_start is not None:
                            await asyncio.sleep(0.005)
                start = CLOCK()
                result = await runtime.interrupt_session("sess_1")
                assert result.ok and result.result["interrupted"]
                self.stops.append(CLOCK() - start)
                sdk.requests.clear()
        finally:
            await runtime.stop()

    async def close(self):
        await self.strict.aclose()
        self.legacy.close()
        await self.client.aclose()


async def settled(s):
    sync = s.sync
    start = CLOCK()
    report = start + 5
    async with asyncio.timeout(90):
        while True:
            if CLOCK() > report:
                emit(
                    wait_s=round(CLOCK() - start, 1),
                    in_flight=list(sync._inflight),
                    full=len(sync._full_pending),
                    states=len(sync._state_pending),
                    failures=sync._failures,
                    inventory=sync._inventory_needed,
                    last_read=s.reads[-1] if s.reads else None,
                    reads=len(s.reads),
                    batch_count=len(s.sent),
                )
                report = CLOCK() + 5
            if sync._terminal or sync._closed:
                raise AssertionError("subscriber stopped")
            if (
                sync._handshake
                and len(sync._known) == SESSIONS
                and not sync._inventory_needed
                and not sync._scan_task
                and not sync._inflight
                and not sync._full_pending
                and not sync._state_pending
                and not sync._reset_needed
            ):
                return
            await asyncio.sleep(0.02)


async def reconnect(s, ingest, native_api):
    old = s.streams[-1]
    old.queue.put_nowait(None)
    async with asyncio.timeout(45):
        while old is s.streams[-1]:
            await asyncio.sleep(0.01)
    assert old.closed
    s.streams[:] = s.streams[-1:]
    ingest.latest.clear()
    status = native_api.transition()
    start = CLOCK()
    s.streams[-1].queue.put_nowait(frame(CONNECTED))
    async with asyncio.timeout(90):
        while len(ingest.latest) < SESSIONS:
            await asyncio.sleep(0.02)
    elapsed = CLOCK() - start
    for n in s.natives:
        assert ingest.latest[s.identity.session_id(s.source, n)] == (
            status if n in native_api.running else "error"
        )
    return elapsed


async def stimulate(s, ingest, native_api):
    stream = s.streams[-1]
    status = native_api.transition()
    start = CLOCK()
    pending_at_event = len(s.sync._state_pending)
    for n in s.natives[:ACTIVE]:
        aa = s.identity.session_id(s.source, n)
        assert ingest.latest[aa] != status
        ingest.awaiting[aa] = (CLOCK(), status)
        for packet in native_api.events(n):
            stream.queue.put_nowait(packet)
    async with asyncio.timeout(60):
        while not stream.queue.empty() or ingest.awaiting:
            await asyncio.sleep(0.02)
    if CLOCK() - start > 1:
        emit(
            phase="delayed_state",
            pending_at_event=pending_at_event,
            round=native_api.round,
            state=quantiles(ingest.state_ms[-ACTIVE:]),
        )
    s.reads.clear()
    await settled(s)


async def load(root, options, ingest):
    native_api = NativeReplay()
    recovery = []
    start = CLOCK()
    s = None
    for epoch in range(options.starts):
        if s is None:
            s = await setup(root, count=SESSIONS, runtime=True, replay=native_api)
            s.base._strict_ingest_notifications = ingest.strict.ingest
        else:
            s.streams.clear()
            await s.runtime.start()
            s.sync = s.runtime._sync
            s.source = s.runtime._verified
            s.client = s.runtime._client
            s.clients[:] = [s.client]
        # Measure recovery from the new handshake, without transport backoff.
        # Undo the fast retry limits used by the unit-test setup helper.
        s.sync._retry_min, s.sync._retry_max = 1.0, 30.0
        try:
            await connect(s)
            await settled(s)
            emit(phase="inventory", s=round(CLOCK() - start, 2), counts=ingest.counts)
            for n in s.natives[:ACTIVE]:
                s.sync.request(n)
            await settled(s)
            assert len(s.sync._watched) == ACTIVE
            if epoch == 0:
                sample(root, "warm", s)
            for step in range(options.reconnects):
                interval = options.seconds / options.starts / options.reconnects
                deadline = start + interval * (epoch * options.reconnects + step + 1)
                await stimulate(s, ingest, native_api)
                recovery.append(await reconnect(s, ingest, native_api))
                await settled(s)
                while CLOCK() < deadline:
                    await asyncio.sleep(min(6, max(0, deadline - CLOCK())))
                    if CLOCK() < deadline:
                        await stimulate(s, ingest, native_api)
                emit(
                    elapsed=round(CLOCK() - start, 1),
                    epoch=epoch + 1,
                    reconnect=len(recovery),
                    last_recovery=round(recovery[-1], 3),
                    codex_delta=quantiles(ingest.deltas),
                    codex_stop=quantiles(ingest.stops),
                    opencode_state=quantiles(ingest.state_ms),
                    counts=ingest.counts,
                    history_pages=native_api.counts["/api/session/ses_0/message"],
                    fallback_peak=ingest.queue_max,
                    batch_peak=ingest.batch_max,
                )
                sample(root, "active", s)
        finally:
            await close(s)
            assert not s.client._responses and all(
                stream.closed for stream in s.streams
            )
            s.reads.clear()
        sample(root, "stopped")
    assert native_api.counts["/api/session/ses_0/message"] >= 6
    assert not ingest.awaiting
    assert len(recovery) == options.starts * options.reconnects
    assert len(ingest.state_ms) >= ACTIVE * len(recovery)
    emit(phase="replay", recovery=quantiles(recovery), wall_s=round(CLOCK() - start, 2))


async def run(root, options):
    ingest = Ingest()
    flush = asyncio.create_task(ingest.legacy.flush_loop())
    codex = asyncio.create_task(ingest.codex())
    replay = None
    try:
        await asyncio.sleep(options.baseline)
        for task in (codex, flush):
            if task.done():
                await task
        sample(root, "baseline")
        emit(codex_delta=quantiles(ingest.deltas), codex_stop=quantiles(ingest.stops))
        assert ingest.stops and ingest.deltas
        ingest.stops.clear()
        ingest.deltas.clear()
        replay = asyncio.create_task(load(root, options, ingest))
        done, _ = await asyncio.wait(
            (replay, codex, flush), return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            await task
        assert replay.done() and not codex.done() and not flush.done()
        emit(
            phase="combined",
            codex_delta=quantiles(ingest.deltas),
            codex_stop=quantiles(ingest.stops),
            opencode_state=quantiles(ingest.state_ms),
        )
    finally:
        for task in (replay, codex, flush):
            if task is None or task.done():
                continue
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await ingest.close()
    sample(root, "closed")
    await asyncio.sleep(options.cooldown)
    sample(root, "cooldown")
    assert len(asyncio.all_tasks()) == 1


def main():
    logger.remove()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=7200)
    parser.add_argument("--starts", type=int, default=10)
    parser.add_argument("--reconnects", type=int, default=10, help="Per start")
    parser.add_argument("--baseline", type=int, default=60)
    parser.add_argument("--cooldown", type=int, default=600)
    options = parser.parse_args()
    if (
        min(
            options.seconds,
            options.starts,
            options.reconnects,
            options.baseline,
            options.cooldown,
        )
        < 1
    ):
        parser.error("Each time and count must be positive")
    with TemporaryDirectory(
        dir=options.scratch.resolve(strict=True), prefix="opencode-replay-"
    ) as tmp:
        asyncio.run(run(Path(tmp), options))


if __name__ == "__main__":
    main()
