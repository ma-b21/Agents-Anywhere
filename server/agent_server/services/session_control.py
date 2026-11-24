"""Serialize OpenCode ownership without blocking the read-sync timeline lane.

Use the app's existing coordinator: Redis provides renewable cross-worker locks;
without Redis the bounded local lock cache supports a single Server process.
The namespace is deliberately separate from revision/timeline fences.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from agent_server.infra.redis_coordinator import RedisCoordinator


class SessionControl:
    def __init__(self, coordinator: RedisCoordinator) -> None:
        self._coordinator = coordinator

    @staticmethod
    def _name(session_id: str) -> str:
        return f"opencode-control:{session_id}"

    @asynccontextmanager
    async def fence(self, session_id: str) -> AsyncIterator[None]:
        # Creation has a 60-second RPC deadline. Waiting does not expire the
        # holder's lease; coordinator renewal cancels a holder on ownership loss.
        async with self._coordinator.lock(
            self._name(session_id), timeout_seconds=75, lease_seconds=120
        ):
            yield

    async def assert_owned(self, session_id: str) -> None:
        if not self._coordinator.distributed:
            return
        key, token = self._coordinator.lock_fence(self._name(session_id))
        current = await self._coordinator.client.get(key)
        if isinstance(current, bytes):
            current = current.decode("utf-8")
        if current != token:
            raise RuntimeError("OpenCode session control ownership was lost")
