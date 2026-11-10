"""Explicit live subscription -> bounded dirty window; no scheduler or replay."""

from __future__ import annotations

import asyncio

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.events import MAX_EVENT_BYTES
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource
from connector.runtimes.opencode.window import LiveEventWindow

# Only shapes independently evidenced in the pinned synthetic native fixtures.
# Broader/unknown native events remain global invalidations, even with a hint.
_SCOPED_TYPES = frozenset(
    {
        "session.execution.started",
        "session.execution.failed",
        "session.execution.interrupted",
        "session.step.started",
        "session.step.ended",
        "session.text.started",
        "session.text.delta",
        "session.text.ended",
        "session.inbox.enqueued",
        "session.inbox.delivered",
    }
)


def _session_hint(event):
    if event["type"] not in _SCOPED_TYPES or not isinstance(event["data"], dict):
        return None
    hint = event["data"].get("sessionID")
    try:
        OpenCodeClient._session_path(hint)
    except RuntimeInvalidRequestError:
        return None
    return hint


class LiveEventSubscriber:
    """One run owns window connection state under the runtime subscription lock.

    All subscribers of a window share that lock. Only they call open/close;
    other components may require_runtime_reconcile. The caller owns the client,
    bounded task admission, cancellation and retry/backoff. This helper does not
    create tasks, publish events or certify session/inventory readiness.
    """

    def __init__(
        self,
        *,
        client: OpenCodeClient,
        identity: SourceIdentityStore,
        source: VerifiedSource,
        window: LiveEventWindow,
        subscription_lock: asyncio.Lock,
    ):
        if not isinstance(subscription_lock, asyncio.Lock):
            raise TypeError("OpenCode subscription requires its runtime-owned lock")
        self._client = client
        self._identity = identity
        self._source = source
        self._window = window
        self._lock = subscription_lock
        self._check_client()

    def _check_client(self):
        if not isinstance(self._client, OpenCodeClient):
            raise TypeError("OpenCode subscription requires the bounded native client")
        if (
            not isinstance(self._client.limits, OpenCodeClientLimits)
            or self._client.limits.max_event_bytes > MAX_EVENT_BYTES
        ):
            raise ValueError("OpenCode subscription exceeds the bounded event budget")

    def _check(self):
        self._identity.assert_current(self._source)
        self._check_client()
        self._identity.assert_endpoint(self._source, self._client.endpoint.url)

    async def run(self) -> None:
        # A cancelled waiter has no ownership and must not close another run's
        # window. Check the original source after acquiring before taking over.
        async with self._lock:
            self._check()
            self._window.close()
            try:
                async with self._client.event_subscription() as events:
                    self._check()
                    self._window.open()
                    first = True
                    async for event in events:
                        self._check()
                        if event["type"] == "server.connected":
                            if event["data"] != {}:
                                raise OpenCodeProtocolError()
                            if not first:
                                self._window.require_runtime_reconcile()
                        elif first:
                            raise OpenCodeProtocolError()
                        else:
                            self._window.append(event, session_id=_session_hint(event))
                        first = False
                        # A stream can deliver many frames in one HTTP chunk.
                        # Explicitly yield so reconciliation/cancellation runs.
                        await asyncio.sleep(0)
                        self._check()
            finally:
                self._window.close()
