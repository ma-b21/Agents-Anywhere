"""Two bounded native history passes and missing hides; never session readiness."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from contextlib import AsyncExitStack, aclosing
from dataclasses import asdict, dataclass

from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeIncompleteError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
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
from connector.runtimes.opencode.timeline_missing_publish import MissingMessagePublisher
from connector.runtimes.opencode.timeline_publish import TimelinePublisher
from connector.runtimes.opencode.window import LiveEventWindow, WindowTicket

MAX_PAGE_MESSAGES = 100
RECENT_PAGE_MESSAGES = 20
MAX_HISTORY_PAGES = 1000
MAX_HISTORY_MESSAGES = 100000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MISSING_PAGES = 100
MAX_MISSING_PAGE_MESSAGES = 1000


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
    missing_candidates: int = 0
    attempted_missing_messages: int = 0
    published_missing_messages: int = 0
    skipped_missing_messages: int = 0
    accepted_missing_items: int = 0
    reused_messages: int = 0


class RecentHistory:
    """Only ACKs seen by this runtime, with no native text or replay payloads."""

    def __init__(self, live):
        self.live = live
        self.entries = OrderedDict()

    def clear(self):
        self.entries.clear()

    def forget_session(self, session_id):
        for key in tuple(self.entries):
            if key[0] == session_id:
                self.entries.pop(key)

    def remember(self, key, epoch, digest, slot, receipt):
        self.entries[key] = (
            epoch,
            digest,
            (slot, receipt.revision, receipt.item_count),
        )
        self.entries.move_to_end(key)
        # Avoid evicting the entire previous pass on a long active session.
        # Only hashes and receipt counters are retained, never message bodies.
        if len(self.entries) > 16384:
            self.entries.popitem(last=False)

    def can_reuse(self, key, epoch, digest, slots, native, message):
        active = self.live.entries.get(native)
        if active is not None and active.handle.message_id == message:
            return False
        if self.entries.get(key) != (epoch, digest, slots.get(key[1])):
            return False
        self.entries.move_to_end(key)
        return True


def _projection_digest(projection):
    return hashlib.sha256(
        json.dumps(
            asdict(projection),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).digest()


class HistoryReconciler:
    """Runtime supplies index-wide history lock and a different publication lock.

    ALL users of this index's single staging table must share history_lock.
    Lock ordering is history -> publisher's publication lock; callers must not
    hold publication_lock while calling reconcile. Caller bounds waiting tasks
    and owns subscriptions/retries. This object starts no tasks and never clears
    dirty tickets or claims notices/meta/whole-session readiness.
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
        self._missing_publisher = MissingMessagePublisher(
            index=index,
            host=host,
            source=source,
            window=window,
            runtime_id=runtime_id,
            publication_lock=publication_lock,
        )
        self._check_client()
        self.recent: RecentHistory | None = None
        self._original_client = client
        self._original_endpoint = client.endpoint
        self._original_limits = client.limits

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
        self._publisher._check(ticket, native_session_id)
        self._check_client()
        self._index._identity.assert_endpoint(self._source, self._client.endpoint.url)
        if (
            self._client is not self._original_client
            or self._client.endpoint is not self._original_endpoint
            or self._client.limits is not self._original_limits
            or self._client._closed
        ):
            raise OpenCodeCalibrationChanged()

    async def _pages(self, native_session_id, ticket, *, scan=None):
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
                if scan is not None and not terminal and self.recent is not None:
                    await self._publish_recent(
                        native_session_id, ticket, scan, page["data"]
                    )
                    self._check(ticket, native_session_id)
                    scan = None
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

    async def _publish_recent(self, native, ticket, scan, first_page):
        """Show the latest page before scanning a long imported conversation.

        This optional GET cannot prove completeness or hide missing items.
        A full pass still verifies ordering, scope and every native message.
        """
        try:
            page = await self._client.read_json(
                self._client._session_path(native, "/message"),
                {"limit": str(RECENT_PAGE_MESSAGES), "order": "desc"},
            )
        except (OpenCodeHTTPError, OpenCodeProtocolError, OpenCodeTransportError):
            return  # Older services or large pages can still use the normal scan.
        self._check(ticket, native)
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("cursor"), dict)
            or not isinstance(page.get("data"), list)
            or not 0 < len(page["data"]) <= RECENT_PAGE_MESSAGES
        ):
            return
        messages = page["data"]
        ids = [self._message_id(m) for m in messages]
        oldest = [self._message_id(m) for m in first_page]
        overlap = [mid for mid in ids[::-1] if mid in oldest]
        # A service that ignored order=desc must not reserve reversed slots.
        if overlap and (
            overlap != oldest[-len(overlap) :] or overlap != ids[::-1][: len(overlap)]
        ):
            return
        if len(ids) != len(set(ids)):
            return
        if not self._index.reserve_recent(self._source, scan, ids[::-1]):
            return
        recent = self.recent
        slots = self._index.acknowledged_slots(
            self._source, native, scan, [_native_hash(mid) for mid in ids]
        )
        for message, mid in zip(messages, ids, strict=True):
            self._check(ticket, native)
            projection = project_native_message(
                message,
                native_session_id=native,
                identity=self._index._identity,
                source=self._source,
                runtime_id=self._runtime_id,
                first_order_seq=0,
                revision=1,
            )
            key = (scan.session_id, _native_hash(mid))
            digest = _projection_digest(projection)
            if recent.can_reuse(key, ticket.epoch, digest, slots, native, mid):
                continue
            recent.entries.pop(key, None)
            slot = self._index.message_slot(self._source, native, mid)
            receipt = await self._publisher.publish_message(
                native,
                mid,
                projection,
                ticket=ticket,
            )
            self._check(ticket, native)
            if not receipt.fully_accepted:
                raise OpenCodeIncompleteError()
            recent.remember(key, ticket.epoch, digest, slot, receipt)
            await asyncio.sleep(0)

    async def reconcile(
        self, native_session_id: str, *, ticket: WindowTicket
    ) -> HistoryReadResult:
        native_session_id = _native_id(native_session_id, "ses")
        # Do not take publication_lock here: publisher acquires it per message.
        async with AsyncExitStack() as locks:
            await locks.enter_async_context(self._history_lock)
            self._check(ticket, native_session_id)
            scan = self._index.begin_layout(self._source, native_session_id)
            layout_digest = hashlib.sha256()
            async with aclosing(
                self._pages(native_session_id, ticket, scan=scan)
            ) as pages:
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
            if self.recent is not None:
                # Runtime owners hold a per-session lock. Once staging is
                # complete, another session can open while this one backfills.
                await locks.aclose()
            # Do not retain the first pass's last page during the second pass.
            messages = ids = None

            observed = attempted = published = accepted = reused = 0
            missing_candidates = missing_attempted = missing_published = (
                missing_skipped
            ) = missing_accepted = 0
            representation_complete = True
            second_pass_complete = False
            history_digest = hashlib.sha256()
            previous_slot = -1

            def read_guard():
                self._check(ticket, native_session_id)
                if self._index._layouts.get(layout.session_id) is not layout:
                    raise OpenCodeCalibrationChanged()

            def missing_guard():
                read_guard()
                if not second_pass_complete:
                    raise OpenCodeIncompleteError()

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
                    missing_candidates,
                    missing_attempted,
                    missing_published,
                    missing_skipped,
                    missing_accepted,
                    reused,
                )

            async with aclosing(self._pages(native_session_id, ticket)) as pages:
                async for messages in pages:
                    recent = self.recent
                    slots = {}
                    if recent is not None and recent.entries:
                        hashes = [_native_hash(self._message_id(m)) for m in messages]
                        slots = self._index.acknowledged_slots(
                            self._source,
                            native_session_id,
                            layout,
                            [
                                h
                                for h in hashes
                                if (layout.session_id, h) in recent.entries
                            ],
                        )
                    for message in messages:
                        self._check(ticket, native_session_id)
                        native_id = self._message_id(message)
                        key = (layout.session_id, _native_hash(native_id))
                        slot = (
                            slots[key[1]][0]
                            if key[1] in slots
                            else self._index.message_slot(
                                self._source, native_session_id, native_id
                            )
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
                        if recent is not None:
                            digest = _projection_digest(projection)
                            read_guard()
                            if recent.can_reuse(
                                key,
                                ticket.epoch,
                                digest,
                                slots,
                                native_session_id,
                                native_id,
                            ):
                                reused += 1
                                del projection
                                await asyncio.sleep(0)
                                read_guard()
                                continue
                            recent.entries.pop(key, None)
                        attempted += 1
                        receipt = await self._publisher.publish_message(
                            native_session_id,
                            native_id,
                            projection,
                            ticket=ticket,
                            guard=read_guard,
                        )
                        self._check(ticket, native_session_id)
                        accepted += receipt.accepted_items
                        if not receipt.fully_accepted:
                            return result(False)
                        if recent is not None:
                            recent.remember(key, ticket.epoch, digest, slot, receipt)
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
            if not representation_complete:
                # Known parts have been ACKed. An incomplete projection cannot
                # authorize hiding previously observed native messages.
                return result(True)
            second_pass_complete = True
            # Release the last native page/projection before missing enumeration.
            messages = message = None
            cursor = None
            for _ in range(MAX_MISSING_PAGES):
                missing_guard()
                page = self._index.missing_message_page(
                    self._source,
                    native_session_id,
                    layout,
                    after=cursor,
                    limit=MAX_MISSING_PAGE_MESSAGES,
                )
                for candidate in page.items:
                    missing_guard()
                    missing_candidates += 1
                    if missing_candidates > MAX_HISTORY_MESSAGES:
                        raise OpenCodeIncompleteError()
                    if self.recent is not None:
                        self.recent.entries.pop(
                            (layout.session_id, candidate.native_hash), None
                        )
                    receipt = await self._missing_publisher.publish_missing(
                        native_session_id,
                        layout,
                        candidate.native_hash,
                        ticket=ticket,
                        guard=missing_guard,
                    )
                    missing_guard()
                    if receipt is None:
                        missing_skipped += 1
                    else:
                        missing_attempted += 1
                        missing_accepted += receipt.accepted_items
                        if not receipt.fully_accepted:
                            return result(False)
                        missing_published += 1
                    del receipt
                    await asyncio.sleep(0)
                    missing_guard()
                if page.next_cursor is None:
                    missing_guard()
                    return result(True)
                cursor = page.next_cursor
            raise OpenCodeIncompleteError()
