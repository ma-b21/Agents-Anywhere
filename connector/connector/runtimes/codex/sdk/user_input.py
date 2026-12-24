"""Keep the SDK reader flowing while a Codex question is unanswered.

Only the Connector retains the actual JSON-RPC id and transport. The UI sees a
fresh opaque id for each request, even when an app-server restarts at id zero.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from connector.logging import logger
from connector.runtime_protocol import RuntimeConflictError
from connector.runtimes.codex.domain.input_requests import (
    INPUT_CLOSED,
    INPUT_METHOD,
    INPUT_PREFIX,
    CodexInput,
    required_text,
)

Writer = Callable[[dict[str, Any]], None]


@dataclass(slots=True)
class PendingInput:
    rpc_id: str | int
    thread: str
    turn: str
    write: Writer


class UserInputBroker:
    def __init__(self, notify: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        self.notify = notify
        self._delivery = asyncio.Lock()
        self._ended: deque[tuple[str, str]] = deque(maxlen=256)
        self.pending: dict[str, PendingInput] = {}
        self.closed = False
        self.loop = asyncio.get_running_loop()
        self.tasks: set[asyncio.Task[None]] = set()

    def dispatch(self, message: dict[str, Any], write: Writer) -> bool:
        """Called by the one SDK reader thread, in transport order."""
        method = message.get("method")
        if method == INPUT_METHOD and "id" in message:
            self.loop.call_soon_threadsafe(self._enqueue, self.receive, message, write)
            return True
        if method == "serverRequest/resolved":
            self.loop.call_soon_threadsafe(
                self._enqueue, self.resolved, message.get("params")
            )
        return False

    def disconnected(self) -> None:
        if not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._enqueue, self.close)

    def _enqueue(self, fn, *args) -> None:
        if self.closed:
            return
        task = self.loop.create_task(fn(*args))
        self.tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Codex input request transport failed")

    async def receive(self, message: dict[str, Any], write: Writer) -> None:
        params = message.get("params")
        rpc_id = message.get("id")
        if (
            self.closed
            or type(rpc_id) not in (int, str)
            or any(p.rpc_id == rpc_id for p in self.pending.values())
        ):
            return
        try:
            if not isinstance(params, dict):
                raise TypeError("Missing parameters")
            thread = required_text(params.get("threadId"))
            turn = required_text(params.get("turnId"))
            required_text(params.get("itemId"))
            CodexInput.parse(params)
            if (thread, turn) in self._ended:
                raise ValueError("Turn already ended")
        except (ValueError, TypeError):
            logger.warning("Declined an invalid or secret Codex input request")
            await asyncio.to_thread(write, {"id": rpc_id, "result": {"answers": {}}})
            return
        key = INPUT_PREFIX + uuid4().hex
        self.pending[key] = PendingInput(rpc_id, thread, turn, write)
        try:
            async with self._delivery:
                if key not in self.pending:
                    return
                await self.notify(
                    {
                        "id": key,
                        "method": INPUT_METHOD,
                        "params": {
                            k: params[k]
                            for k in ("threadId", "turnId", "itemId", "questions")
                        },
                    }
                )
        except Exception:
            # Do not leave the running native tool waiting for a missing UI.
            await self.finish(key, send_cancel=True)
            raise

    async def submit(self, key: str, result: Mapping[str, Any]) -> None:
        if set(result) != {"answers"} or key not in self.pending:
            raise RuntimeConflictError("Codex question is no longer open")
        pending = self.pending.pop(key)
        try:
            await asyncio.to_thread(
                pending.write, {"id": pending.rpc_id, "result": dict(result)}
            )
        except Exception:  # noqa: BLE001 - the SDK transports expose different error types
            # The native write may have reached the other end. Never auto-replay.
            await self._closed(key, pending)
            raise RuntimeConflictError("Could not confirm Codex answer") from None

    async def resolved(self, params: Any) -> None:
        if not isinstance(params, Mapping):
            return
        for key, pending in tuple(self.pending.items()):
            if pending.thread == params.get(
                "threadId"
            ) and pending.rpc_id == params.get("requestId"):
                await self.finish(key)
                break

    async def end_turn(self, thread: str, turn: str | None) -> None:
        if turn is not None:
            self._ended.append((thread, turn))
        for key, pending in tuple(self.pending.items()):
            if pending.thread == thread and (turn is None or pending.turn == turn):
                await self.finish(key, send_cancel=True)

    async def _closed(self, key: str, pending: PendingInput) -> None:
        try:
            async with self._delivery:
                await self.notify(
                    {
                        "id": key,
                        "method": INPUT_CLOSED,
                        "params": {
                            "threadId": pending.thread,
                            "turnId": pending.turn,
                        },
                    }
                )
        except Exception:  # noqa: BLE001 - a disconnected host must not block SDK shutdown
            logger.warning("Could not publish closed Codex question")

    async def finish(self, key: str, send_cancel: bool = False) -> None:
        pending = self.pending.pop(key, None)
        if pending is None:
            return
        if send_cancel:
            try:
                await asyncio.to_thread(
                    pending.write, {"id": pending.rpc_id, "result": {"answers": {}}}
                )
            except Exception:  # noqa: BLE001 - best effort on a closing transport
                logger.debug("Codex input channel already closed")
        await self._closed(key, pending)

    async def close(self) -> None:
        self.closed = True
        for key in tuple(self.pending):
            await self.finish(key)
