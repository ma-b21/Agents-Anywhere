"""Guarded hash-only hidden publication; caller owns native read completion."""

from __future__ import annotations

from connector.runtimes.opencode.timeline_missing import MissingMessageLedger
from connector.runtimes.opencode.timeline_missing_delivery import (
    MissingMessageReceiptJournal,
)
from connector.runtimes.opencode.timeline_publish import (
    MessagePublishResult,
    _StrictTimelinePublisher,
)


class MissingMessagePublisher(_StrictTimelinePublisher):
    """No default authorization from a first-pass LayoutCommit alone.

    Required synchronous guard must certify the completed second pass, original
    client/endpoint/limits/layout/ticket. Caller holds the index-wide history lock
    and never holds publication_lock before invoking this method.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._ledger = MissingMessageLedger(self._index, runtime_id=self._runtime_id)
        self._journal = MissingMessageReceiptJournal(
            self._index, runtime_id=self._runtime_id
        )

    async def publish_missing(
        self, native_session_id, layout, native_message_hash, *, ticket, guard
    ) -> MessagePublishResult | None:
        if not callable(guard):
            raise TypeError(
                "OpenCode missing publication requires a completed-read guard"
            )
        self._check(ticket, native_session_id, guard)
        async with self._lock:
            self._check(ticket, native_session_id, guard)
            prepared = self._ledger.prepare(
                self._source, native_session_id, layout, native_message_hash
            )
            self._check(ticket, native_session_id, guard)
            if prepared is None:
                return None
            attempt = self._journal.prepare(self._source, native_session_id, prepared)
            return await self._drain(
                native_session_id,
                prepared,
                attempt,
                ticket=ticket,
                guard=guard,
                representation_complete=True,
            )
