"""One-message, fenced strict publication; no native reads or runtime scheduler."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, replace

from connector.runtime_protocol.ingest_receipt import (
    MAX_STRICT_INGEST_BYTES,
    MAX_STRICT_INGEST_ITEMS,
)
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
from connector.runtimes.opencode.timeline_receipts import (
    TimelineReceiptJournal,
    accepted_timeline_units,
)
from connector.runtimes.opencode.window import (
    LiveEventWindow,
    SessionCleanProof,
    WindowTicket,
)

MAX_ARCHIVE_MESSAGES = 16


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

    async def _send(self, native, ticket, guard, notifications):
        self._check(ticket, native, guard)
        failed = False
        try:
            receipts = await self._host.publish_runtime_notifications_strict(
                "opencode", notifications, runtime_id=self._runtime_id
            )
        except Exception:  # noqa: BLE001 -- no echoed prompts/errors
            failed = True
        self._check(ticket, native, guard)
        if failed:
            raise OpenCodeProjectionUnavailable()
        return receipts

    async def _drain(
        self,
        native_session_id,
        prepared,
        attempt,
        *,
        ticket,
        guard,
        representation_complete,
        journal=None,
    ):
        journal = self._journal if journal is None else journal
        accepted_items = 0
        try:
            for i, batch in enumerate(attempt.batches):
                receipts = await self._send(
                    native_session_id, ticket, guard, batch.notifications()
                )
                accepted = journal.acknowledge(self._source, attempt, i, receipts)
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
            journal.abandon(attempt)


class TimelinePublisher(_StrictTimelinePublisher):
    """Native-ID publication with an optional synchronous original-read guard."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._ledger = PartLedger(self._index, runtime_id=self._runtime_id)
        self._journal = TimelineReceiptJournal(self._index, runtime_id=self._runtime_id)
        self.on_message = None

    async def publish_archive(self, native, entries, *, ticket, guard):
        """Share a transport request, never a receipt, across old messages."""
        if not 1 <= len(entries) <= MAX_ARCHIVE_MESSAGES or len(
            {mid for mid, _ in entries}
        ) != len(entries):
            raise ValueError("Invalid OpenCode archive group")
        self._check(ticket, native, guard)
        results = []
        group = []
        size = units = 0

        def record(prepared, result):
            self._check(ticket, native, guard)
            if result.fully_accepted and self.on_message is not None:
                mid, projection = entries[len(results)]
                self.on_message(native, mid, projection, prepared, ticket)
            results.append(result)

        async def flush():
            nonlocal size, units
            if not group:
                return
            notifications = [
                n for _, attempt, _ in group for n in attempt.batches[0].notifications()
            ]
            receipts = await self._send(native, ticket, guard, notifications)
            accepted_timeline_units(receipts, len(notifications))
            offset = 0
            for log, attempt, prepared in group:
                self._check(ticket, native, guard)
                batch = attempt.batches[0]
                count = len(batch.units)
                scoped = tuple(
                    replace(r, index=i)
                    for i, r in enumerate(receipts[offset : offset + count])
                )
                offset += count
                accepted = log.acknowledge(self._source, attempt, 0, scoped)
                if accepted is None:
                    raise OpenCodeCalibrationChanged()
                record(
                    prepared,
                    MessagePublishResult(
                        prepared.session_id,
                        prepared.revision,
                        1,
                        1,
                        len(prepared.items),
                        sum(len(batch.units[i]) for i in accepted),
                        prepared.representation_complete,
                    ),
                )
            group.clear()
            size = units = 0

        async with self._lock:
            try:
                for mid, projection in entries:
                    self._check(ticket, native, guard)
                    prepared = self._ledger.prepare_message(
                        self._source, native, mid, projection
                    )
                    self._check(ticket, native, guard)
                    log = TimelineReceiptJournal(
                        self._index, runtime_id=self._runtime_id
                    )
                    attempt = log.prepare_message(self._source, native, mid, prepared)
                    batch = attempt.batches[0]
                    # Summing complete envelopes overestimates the combined size.
                    if (
                        len(attempt.batches) > 1
                        or size + len(batch.payload) > MAX_STRICT_INGEST_BYTES
                        or units + len(batch.units) > MAX_STRICT_INGEST_ITEMS
                    ):
                        await flush()
                    if len(attempt.batches) > 1:
                        record(
                            prepared,
                            await self._drain(
                                native,
                                prepared,
                                attempt,
                                ticket=ticket,
                                guard=guard,
                                journal=log,
                                representation_complete=prepared.representation_complete,
                            ),
                        )
                    else:
                        group.append((log, attempt, prepared))
                        size += len(batch.payload)
                        units += len(batch.units)
                await flush()
                self._check(ticket, native, guard)
                return results
            finally:
                for log, attempt, _ in group:
                    log.abandon(attempt)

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
