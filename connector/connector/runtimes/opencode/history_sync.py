"""Two bounded native history passes; never whole-session readiness or deletion."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import aclosing
from dataclasses import dataclass

from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.errors import (
    OpenCodeIncompleteError,
    OpenCodeProtocolError,
)
from connector.runtimes.opencode.identity import VerifiedSource
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.runtimes.opencode.timeline import project_native_message
from connector.runtimes.opencode.timeline_index import (
    OpenCodeIndexError,
    TimelineIndex,
    _native_hash,
    _native_id,
)
from connector.runtimes.opencode.timeline_publish import TimelinePublisher
from connector.runtimes.opencode.window import LiveEventWindow, WindowTicket

MAX_PAGE_MESSAGES = 100
MAX_HISTORY_PAGES = 1000
MAX_HISTORY_MESSAGES = 100000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class HistoryReadResult:
    session_id: str
    layout_revision: int
    layout_messages: int
    read_complete: bool
    observed_messages: int
    attempted_messages: int
    published_messages: int
    accepted_items: int
    # Only the projections actually visited. Not readiness of unread history.
    representation_complete: bool


class HistoryReconciler:
    """Runtime supplies index-wide history lock and a different publication lock.

    ALL users of this index's single staging table must share history_lock.
    Lock ordering is history -> publisher's publication lock; callers must not
    hold publication_lock while calling reconcile. Caller bounds waiting tasks
    and owns subscriptions/retries. This object starts no tasks and never clears
    dirty tickets or claims deleted messages/notices have been reconciled.
    """

    def __init__(
        self,
        *,
        client: OpenCodeClient,
        index: TimelineIndex,
        host: RuntimeInstanceHost,
        source: VerifiedSource,
        window: LiveEventWindow,
        runtime_id: str,
        history_lock: asyncio.Lock,
        publication_lock: asyncio.Lock,
    ):
        if (
            not isinstance(history_lock, asyncio.Lock)
            or not isinstance(publication_lock, asyncio.Lock)
            or history_lock is publication_lock
        ):
            raise ValueError("OpenCode history requires distinct runtime-owned locks")
        self._client = client
        self._index = index
        self._source = source
        self._window = window
        self._history_lock = history_lock
        self._runtime_id = runtime_id
        self._publisher = TimelinePublisher(
            index=index,
            host=host,
            source=source,
            window=window,
            runtime_id=runtime_id,
            publication_lock=publication_lock,
        )
        self._check_client()

    def _check_client(self):
        if not isinstance(self._client, OpenCodeClient):
            raise TypeError("OpenCode history requires the bounded native client")
        limits = self._client.limits
        if not isinstance(limits, OpenCodeClientLimits) or any(
            getattr(limits, name) > ceiling
            for name, ceiling in (
                ("max_json_bytes", MAX_RESPONSE_BYTES),
                ("max_pages", MAX_HISTORY_PAGES),
                ("max_items", MAX_HISTORY_MESSAGES),
            )
        ):
            raise ValueError("OpenCode history client exceeds the bounded read budget")

    def _check(self, ticket, native_session_id):
        self._index._check(self._source)
        self._check_client()
        self._index._identity.assert_endpoint(self._source, self._client.endpoint.url)
        if (
            not isinstance(ticket, WindowTicket)
            or ticket.session_id != native_session_id
            or not self._window.is_current(ticket)
        ):
            raise OpenCodeCalibrationChanged()

    async def _pages(self, native_session_id, ticket):
        count = 0
        async with aclosing(
            self._client.iter_message_pages(
                native_session_id, limit=MAX_PAGE_MESSAGES, cursor=None
            )
        ) as pages:
            for _ in range(MAX_HISTORY_PAGES):
                self._check(ticket, native_session_id)
                try:
                    page = await anext(pages)
                except StopAsyncIteration:
                    raise OpenCodeIncompleteError() from None
                self._check(ticket, native_session_id)
                # The client verifies the envelope/cursors and raw response
                # byte budget. It does NOT enforce the requested page length.
                if len(page["data"]) > MAX_PAGE_MESSAGES:
                    raise OpenCodeIncompleteError()
                count += len(page["data"])
                if count > MAX_HISTORY_MESSAGES:
                    raise OpenCodeIncompleteError()
                terminal = page["cursor"].get("next") is None
                yield page["data"]
                self._check(ticket, native_session_id)
                if terminal:
                    return
            raise OpenCodeIncompleteError()

    @staticmethod
    def _message_id(message):
        if not isinstance(message, dict):
            raise OpenCodeProtocolError()
        return _native_id(message.get("id"), "msg_")

    async def reconcile(
        self, native_session_id: str, *, ticket: WindowTicket
    ) -> HistoryReadResult:
        native_session_id = _native_id(native_session_id, "ses")
        # Do not take publication_lock here: publisher acquires it per message.
        async with self._history_lock:
            self._check(ticket, native_session_id)
            scan = self._index.begin_layout(self._source, native_session_id)
            layout_digest = hashlib.sha256()
            async with aclosing(self._pages(native_session_id, ticket)) as pages:
                async for messages in pages:
                    ids = [self._message_id(message) for message in messages]
                    self._index.append_layout_page(self._source, scan, ids)
                    for native_id in ids:
                        layout_digest.update(bytes.fromhex(_native_hash(native_id)))
                    await asyncio.sleep(0)
                    self._check(ticket, native_session_id)
            self._check(ticket, native_session_id)
            layout = self._index.finish_layout(self._source, scan, complete=True)
            self._check(ticket, native_session_id)
            # Do not retain the first pass's last page during the second pass.
            messages = ids = None

            observed = attempted = published = accepted = 0
            representation_complete = True
            history_digest = hashlib.sha256()
            previous_slot = -1

            def result(complete):
                return HistoryReadResult(
                    layout.session_id,
                    layout.revision,
                    layout.observed_messages,
                    complete,
                    observed,
                    attempted,
                    published,
                    accepted,
                    representation_complete,
                )

            async with aclosing(self._pages(native_session_id, ticket)) as pages:
                async for messages in pages:
                    for message in messages:
                        self._check(ticket, native_session_id)
                        native_id = self._message_id(message)
                        slot = self._index.message_slot(
                            self._source, native_session_id, native_id
                        )
                        if slot <= previous_slot:
                            raise OpenCodeIndexError("layout")
                        previous_slot = slot
                        history_digest.update(bytes.fromhex(_native_hash(native_id)))
                        observed += 1
                        if observed > layout.observed_messages:
                            raise OpenCodeIncompleteError()
                        projection = project_native_message(
                            message,
                            native_session_id=native_session_id,
                            identity=self._index._identity,
                            source=self._source,
                            runtime_id=self._runtime_id,
                            first_order_seq=0,
                            revision=1,
                        )
                        representation_complete &= projection.complete
                        attempted += 1
                        receipt = await self._publisher.publish_message(
                            native_session_id, native_id, projection, ticket=ticket
                        )
                        self._check(ticket, native_session_id)
                        accepted += receipt.accepted_items
                        if not receipt.fully_accepted:
                            return result(False)
                        published += 1
                        # Release this message's projection before reading more.
                        del projection, receipt
                        await asyncio.sleep(0)
                        self._check(ticket, native_session_id)
            self._check(ticket, native_session_id)
            if (
                observed != layout.observed_messages
                or history_digest.digest() != layout_digest.digest()
            ):
                raise OpenCodeIncompleteError()
            return result(True)
