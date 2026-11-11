"""One-message, fenced strict publication; no native reads or runtime scheduler."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass

from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.identity import VerifiedSource
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.sessions import _text
from connector.runtimes.opencode.timeline import MessageProjection
from connector.runtimes.opencode.timeline_index import TimelineIndex
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_receipts import TimelineReceiptJournal
from connector.runtimes.opencode.window import (
    LiveEventWindow,
    SessionCleanProof,
    WindowTicket,
)


@dataclass(frozen=True, slots=True)
class MessagePublishResult:
    session_id: str
    revision: int
    request_count: int
    requests_sent: int
    item_count: int
    accepted_items: int
    representation_complete: bool

    @property
    def fully_accepted(self) -> bool:
        """This message's request receipts only; never whole-session readiness."""
        return (
            self.requests_sent == self.request_count
            and self.accepted_items == self.item_count
        )


class _StrictTimelinePublisher:
    """Caller supplies the original read ticket and runtime publication lock.

    The read-only runtime shares this lock with its other strict publishers
    and bounds the tasks waiting on it. This object creates no tasks/queue and
    neither subscribes to native events nor marks a window session reconciled.
    """

    def __init__(
        self,
        *,
        index: TimelineIndex,
        host: RuntimeInstanceHost,
        source: VerifiedSource,
        window: LiveEventWindow,
        runtime_id: str,
        publication_lock: asyncio.Lock,
    ):
        self._index = index
        self._host = host
        self._source = source
        self._window = window
        self._runtime_id = _text(runtime_id, limit=128)
        self._lock = publication_lock
        self._host_scope = self._check_host()

    def _check_host(self):
        if (
            not isinstance(self._host, RuntimeInstanceHost)
            or self._host.instance.runtime_type != "opencode"
            or self._host.instance.runtime_id != self._runtime_id
        ):
            raise ValueError(
                "OpenCode timeline publication requires its matching scoped Host"
            )
        return (
            self._host.connector_id,
            self._host.instance.runtime_type,
            self._host.instance.runtime_id,
            self._host.source_key,
            self._host.session_namespace,
        )

    def _check(self, ticket, native_session_id, guard=None):
        self._index._check(self._source)
        if (
            self._check_host() != self._host_scope
            or not isinstance(ticket, (WindowTicket, SessionCleanProof))
            or ticket.session_id != native_session_id
            or not (
                self._window.is_current(ticket)
                if isinstance(ticket, WindowTicket)
                else self._window.is_sealed(ticket)
            )
        ):
            raise OpenCodeCalibrationChanged()
        if guard is not None:
            if not callable(guard):
                raise TypeError(
                    "OpenCode publication requires a synchronous read guard"
                )
            result = guard()
            if result is not None:
                if inspect.iscoroutine(result):
                    result.close()
                raise ValueError(
                    "OpenCode publication requires a synchronous read guard"
                )
            # A synchronous callback is not trusted to leave the fence intact.
            self._check(ticket, native_session_id)

    async def _drain(
        self,
        native_session_id,
        prepared,
        attempt,
        *,
        ticket,
        guard,
        representation_complete,
    ):
        accepted_items = 0
        try:
            for i, batch in enumerate(attempt.batches):
                self._check(ticket, native_session_id, guard)
                failed = False
                try:
                    receipts = await self._host.publish_runtime_notifications_strict(
                        "opencode", batch.notifications(), runtime_id=self._runtime_id
                    )
                except Exception:  # noqa: BLE001 -- no echoed prompts/errors
                    failed = True
                self._check(ticket, native_session_id, guard)
                if failed:
                    raise OpenCodeProjectionUnavailable()
                accepted = self._journal.acknowledge(self._source, attempt, i, receipts)
                if accepted is None:
                    raise OpenCodeCalibrationChanged()
                self._check(ticket, native_session_id, guard)
                accepted_items += sum(len(batch.units[unit]) for unit in accepted)
                result = MessagePublishResult(
                    prepared.session_id,
                    prepared.revision,
                    len(attempt.batches),
                    i + 1,
                    len(prepared.items),
                    accepted_items,
                    representation_complete,
                )
                if len(accepted) != len(batch.units) or i + 1 == len(attempt.batches):
                    return result
                # Caller still owns a bounded scheduler and this message's lock.
                await asyncio.sleep(0)
                self._check(ticket, native_session_id, guard)
        finally:
            # Identity-based abandon cannot discard another/new attempt.
            self._journal.abandon(attempt)


class TimelinePublisher(_StrictTimelinePublisher):
    """Native-ID publication with an optional synchronous original-read guard."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._ledger = PartLedger(self._index, runtime_id=self._runtime_id)
        self._journal = TimelineReceiptJournal(self._index, runtime_id=self._runtime_id)
        self.on_message = None

    async def publish_message(
        self,
        native_session_id: str,
        native_message_id: str,
        projection: MessageProjection,
        *,
        ticket: WindowTicket,
        guard=None,
    ) -> MessagePublishResult:
        # Acquiring a contended lock is itself an await. No ledger write or
        # fresh ticket can legitimize a read invalidated while waiting here.
        self._check(ticket, native_session_id, guard)
        async with self._lock:
            self._check(ticket, native_session_id, guard)
            prepared = self._ledger.prepare_message(
                self._source, native_session_id, native_message_id, projection
            )
            self._check(ticket, native_session_id, guard)
            attempt = self._journal.prepare_message(
                self._source, native_session_id, native_message_id, prepared
            )
            result = await self._drain(
                native_session_id,
                prepared,
                attempt,
                ticket=ticket,
                guard=guard,
                representation_complete=prepared.representation_complete,
            )
            self._check(ticket, native_session_id, guard)
            if result.fully_accepted and self.on_message is not None:
                self.on_message(
                    native_session_id, native_message_id, projection, prepared, ticket
                )
            return result

    async def publish_live_preview(
        self,
        native_session_id,
        native_message_id,
        projection,
        previews,
        *,
        ticket,
        guard,
    ):
        """Existing slots only, under the original sealed owner's authority."""
        self._check(ticket, native_session_id, guard)
        async with self._lock:
            self._check(ticket, native_session_id, guard)
            prepared = self._ledger._prepare_message(
                self._source,
                native_session_id,
                native_message_id,
                projection,
                existing_only=True,
                previews=previews,
            )
            attempt = self._journal.prepare_message(
                self._source,
                native_session_id,
                native_message_id,
                prepared,
            )
            return await self._drain(
                native_session_id,
                prepared,
                attempt,
                ticket=ticket,
                guard=guard,
                representation_complete=False,
            )
