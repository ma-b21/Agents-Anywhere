"""Explicit live subscription -> bounded dirty window; no scheduler or replay."""

from __future__ import annotations

import asyncio
import inspect
import sys
from collections.abc import Callable

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.events import MAX_EVENT_BYTES
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource
from connector.runtimes.opencode.window import LiveEventWindow

# Session IDs verified in the fixtures, native 2.2.6 runs or ephemeral schemas.
# Broader/unknown native events remain global invalidations, even with a hint.
_SCOPED_TYPES = frozenset(
    {
        "session.execution.started",
        "session.execution.succeeded",
        "session.execution.failed",
        "session.execution.interrupted",
        "session.instructions.updated",
        "session.usage.updated",
        "session.step.started",
        "session.step.streamed",
        "session.step.ended",
        "session.text.started",
        "session.text.delta",
        "session.reasoning.delta",
        "session.reasoning.started",
        "session.reasoning.ended",
        "session.tool.input.delta",
        "session.tool.progress",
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
        notify: Callable[[str, str | None], None] | None = None,
    ):
        if not isinstance(subscription_lock, asyncio.Lock):
            raise TypeError("OpenCode subscription requires its runtime-owned lock")
        self._client = client
        self._identity = identity
        self._source = source
        self._window = window
        self._lock = subscription_lock
        if notify is not None and not callable(notify):
            raise TypeError(
                "OpenCode subscription requires a synchronous wake callback"
            )
        self._notify_callback = notify
        self._loop = asyncio.get_running_loop()
        self._original = (client, identity, source, window, subscription_lock, notify)
        self._endpoint, self._limits = client.endpoint, client.limits
        self._check_client()

    def _notify(self, kind: str, native_id: str | None = None) -> None:
        callback = self._original[-1]
        if callback is None:
            return
        failed = False
        try:
            result = callback(kind, native_id)
            if result is not None:
                if inspect.iscoroutine(result):
                    result.close()
                failed = True
        except Exception:  # noqa: BLE001 -- callback errors can carry local secrets
            failed = True
        if failed:
            raise OpenCodeProtocolError()

    def _check_client(self):
        if not isinstance(self._client, OpenCodeClient):
            raise TypeError("OpenCode subscription requires the bounded native client")
        if (
            not isinstance(self._client.limits, OpenCodeClientLimits)
            or self._client.limits.max_event_bytes > MAX_EVENT_BYTES
        ):
            raise ValueError("OpenCode subscription exceeds the bounded event budget")

    def _check(self):
        if asyncio.get_running_loop() is not self._loop or any(
            current is not original
            for current, original in zip(
                (
                    self._client,
                    self._identity,
                    self._source,
                    self._window,
                    self._lock,
                    self._notify_callback,
                ),
                self._original,
                strict=True,
            )
        ):
            raise OpenCodeProtocolError()
        self._identity.assert_current(self._source)
        self._check_client()
        if (
            self._client.endpoint is not self._endpoint
            or self._client.limits is not self._limits
        ):
            raise OpenCodeProtocolError()
        self._identity.assert_endpoint(self._source, self._client.endpoint.url)

    async def run(self) -> None:
        # A cancelled waiter has no ownership and must not close another run's
        # window. Check the original source after acquiring before taking over.
        self._check()
        window = self._window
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
                            self._notify("connected")
                        elif first:
                            raise OpenCodeProtocolError()
                        else:
                            hint = _session_hint(event)
                            epoch = self._window.epoch
                            admitted = self._window.admit(event, session_id=hint)
                            ephemeral = (
                                admitted is not None
                                and admitted.ephemeral
                                and self._window.epoch == epoch
                            )
                            self._notify(
                                "ephemeral" if ephemeral else "changed",
                                admitted.session_id if admitted is not None else None,
                            )
                        first = False
                        # A stream can deliver many frames in one HTTP chunk.
                        # Explicitly yield so reconciliation/cancellation runs.
                        await asyncio.sleep(0)
                        self._check()
            finally:
                window.close()
                if sys.exception() is None:
                    self._notify("closed")
                else:
                    # Wake cleanup, but never replace a primary cancellation or
                    # stream/source error with an arbitrary callback failure.
                    try:
                        self._notify("closed")
                    except BaseException:  # noqa: BLE001, S110 -- preserve primary, no secrets
                        pass
