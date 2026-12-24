"""Bounded history reads, priority deliveries and verified missing hides."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict, deque
from contextlib import AsyncExitStack, aclosing
from dataclasses import asdict, dataclass

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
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
    MAX_RECENT_SLOTS,
    MESSAGE_SLOT_WIDTH,
    OpenCodeIndexError,
    TimelineIndex,
    _native_hash,
    _native_id,
)
from connector.runtimes.opencode.timeline_missing_publish import MissingMessagePublisher
from connector.runtimes.opencode.timeline_publish import (
    MAX_ARCHIVE_MESSAGES,
    TimelinePublisher,
)
from connector.runtimes.opencode.window import LiveEventWindow, WindowTicket

MAX_PAGE_MESSAGES = 100
RECENT_PAGE_MESSAGES = 20
MAX_HISTORY_PAGES = 1000
MAX_HISTORY_MESSAGES = 100000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MISSING_PAGES = 100
MAX_MISSING_PAGE_MESSAGES = 1000
TAIL_CHECK_INTERVAL = 5.0


class OpenCodeTailChanged(OpenCodeCalibrationChanged):
    """A native append during backfill needs a new read, not a failure cooldown."""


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


class _RecentTurns:
    """Keep page references and IDs only, dropping whole turns from the left."""

    def __init__(self):
        self._turns = deque()
        self._size = 0

    def observe(self, cursor, mid, is_user):
        if is_user:
            self._turns.append((cursor, []))
        if not self._turns or len(self._turns[-1][1]) == MAX_RECENT_SLOTS:
            # For an exceptionally long current turn, keep its input and
            # first steps. The independent descending read covers its tail.
            return
        self._turns[-1][1].append(mid)
        self._size += 1
        if self._size > MAX_RECENT_SLOTS:
            self._size -= len(self._turns.popleft()[1])

    def anchors(self):
        if not self._turns:
            return
        # New work always goes first. Coalesce earlier turns into a single
        # contiguous read, even when a page contains many short inputs.
        yield self._turns.pop()
        if self._turns:
            yield self._turns[0][0], [mid for _, ids in self._turns for mid in ids]


def _fingerprint(projection):
    data = json.dumps(
        asdict(projection),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(data).digest(), len(data)


class _ArchiveGroup:
    """One bounded transport group, owned by the session's current read."""

    def __init__(self, publisher, recent, native, ticket, guard, check_tail):
        self._publisher, self._recent = publisher, recent
        self._native, self._ticket = native, ticket
        self._guard, self._check_tail = guard, check_tail
        self._entries, self._facts = [], []
        self._size = self.published = self.accepted = 0

    async def append(self, mid, projection, key, slot, digest, cost):
        if self._size + cost > 256 * 1024:
            await self.flush()
        self._recent.entries.pop(key, None)
        self._entries.append((mid, projection))
        self._facts.append((key, digest, slot))
        self._size += cost
        if len(self._entries) == MAX_ARCHIVE_MESSAGES or self._size >= 256 * 1024:
            await self.flush()

    async def flush(self):
        if not self._entries:
            return
        await self._check_tail()
        self._guard()
        receipts = await self._publisher.publish_archive(
            self._native, self._entries, ticket=self._ticket, guard=self._guard
        )
        self._guard()
        for (key, digest, slot), receipt in zip(self._facts, receipts, strict=True):
            if receipt.fully_accepted:
                self._recent.remember(key, self._ticket.epoch, digest, slot, receipt)
                self.published += 1
                self.accepted += receipt.accepted_items
        if not all(r.fully_accepted for r in receipts):
            raise OpenCodeIncompleteError()
        self._entries.clear()
        self._facts.clear()
        self._size = 0
        await asyncio.sleep(0)
        self._guard()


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

    async def _pages(self, native_session_id, ticket, *, scan=None, cursor=None):
        count = 0
        async with aclosing(
            self._client.iter_message_pages(
                native_session_id, limit=MAX_PAGE_MESSAGES, cursor=cursor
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
                yield cursor, page["data"]
                cursor = page["cursor"].get("next")
                self._check(ticket, native_session_id)
                if terminal:
                    return
            raise OpenCodeIncompleteError()

    @staticmethod
    def _message_id(message):
        if not isinstance(message, dict):
            raise OpenCodeProtocolError()
        return _native_id(message.get("id"), "msg_")

    async def _publish_recent_turns(self, native, ticket, scan, page, first_page):
        """Find the newest input and recover unacknowledged inputs behind it.

        Keep the original 20 messages, one input and bounded IDs only. On
        older services or an incomplete suffix, leave allocation to the full
        layout. A descending cursor already contains its ordering direction.
        """
        head = page["data"]
        ids = [self._message_id(m) for m in head]
        oldest = [self._message_id(m) for m in first_page]
        user = None
        if len(ids) != len(set(ids)):
            return
        # If order=desc was ignored, never reserve a reversed suffix.
        overlap = [mid for mid in reversed(ids) if mid in oldest]
        if overlap and (
            overlap != oldest[-len(overlap) :] or overlap != ids[::-1][: len(overlap)]
        ):
            return
        suffix = list(ids)

        def reserve():
            return self._index.reserve_recent(self._source, scan, suffix[::-1])

        missing = None
        remaining = RECENT_PAGE_MESSAGES

        async def publish_inputs(block):
            nonlocal user, missing, remaining
            if user is None:
                user = next((m for m in block if m.get("type") == "user"), None)
            if missing is None:
                # An offline turn can be entirely new. Continue past the
                # user until reserve_recent verifies overlap with the old tail.
                if user is None or not reserve():
                    return
                await self._publish_priority(
                    native,
                    ticket,
                    scan,
                    [
                        user,
                        *(m for m in head if m is not user and m.get("type") == "user"),
                    ],
                )
                self._check(ticket, native)
                missing = self._index.unpublished_recent(self._source, scan)
                missing.difference_update(_native_hash(mid) for mid in ids)
            # A newer user can arrive before older reserved inputs have ever
            # reached the server. Don't make those wait for a complete scan.
            inputs = [
                m
                for m in block
                if m.get("type") == "user" and _native_hash(m["id"]) in missing
            ][:remaining]
            if inputs and reserve():
                await self._publish_priority(native, ticket, scan, inputs)
                remaining -= len(inputs)
            missing.difference_update(_native_hash(m["id"]) for m in block)

        async def older():
            if overlap:
                yield first_page[: -len(overlap)][::-1]
                return
            cursor = page["cursor"].get("next")
            if not isinstance(cursor, str) or not cursor or len(cursor) > 8192:
                return
            async with aclosing(
                self._client.iter_message_pages(
                    native, limit=RECENT_PAGE_MESSAGES, cursor=cursor
                )
            ) as pages:
                async for previous in pages:
                    self._check(ticket, native)
                    block = previous["data"]
                    if not 0 < len(block) <= RECENT_PAGE_MESSAGES:
                        return
                    yield block

        await publish_inputs(head)
        budget = 2.0
        loop = asyncio.get_running_loop()
        async with aclosing(older()) as blocks:
            while (missing is None or missing) and remaining and budget > 0:
                started = loop.time()
                try:
                    # Bound optional native reads, never interrupt a strict ACK.
                    async with asyncio.timeout(budget):
                        block = await anext(blocks)
                    budget -= loop.time() - started
                    block_ids = [self._message_id(m) for m in block]
                    if len(set(block_ids)) != len(block_ids) or set(
                        block_ids
                    ).intersection(suffix):
                        break
                    # Once the reads overlap, complete the prefix from the
                    # already verified ascending page instead of requesting it.
                    common = [mid for mid in reversed(block_ids) if mid in oldest]
                    if common and not overlap:
                        if (
                            common != oldest[-len(common) :]
                            or common != block_ids[::-1][: len(common)]
                        ):
                            break
                        block = block + first_page[: -len(common)][::-1]
                    block = block[: MAX_RECENT_SLOTS - len(suffix)]
                    suffix.extend(self._message_id(m) for m in block)
                except (
                    StopAsyncIteration,
                    OpenCodeIncompleteError,
                    OpenCodeProtocolError,
                    RuntimeInvalidRequestError,
                    TimeoutError,
                ):
                    break
                await publish_inputs(block)
                if common or len(suffix) >= MAX_RECENT_SLOTS:
                    break
        self._check(ticket, native)
        if missing is not None:
            head = [m for m in head if m.get("type") != "user"]
        elif not self._index.reserve_recent(self._source, scan, ids[::-1]):
            return
        if head:
            await self._publish_priority(native, ticket, scan, head)

    async def _publish_recent(self, native, ticket, scan, first_page):
        """An optional suffix cannot prove completeness or hide missing items."""
        try:
            page = await self._client.read_json(
                self._client._session_path(native, "/message"),
                {"limit": str(RECENT_PAGE_MESSAGES), "order": "desc"},
            )
        except (OpenCodeHTTPError, OpenCodeProtocolError, OpenCodeTransportError):
            return
        self._check(ticket, native)
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("cursor"), dict)
            or not isinstance(page.get("data"), list)
            or not 0 < len(page["data"]) <= RECENT_PAGE_MESSAGES
        ):
            return
        await self._publish_recent_turns(native, ticket, scan, page, first_page)
        self._check(ticket, native)

    async def _tail_changed(self, native, first_id, last_id):
        # An independent native process can append without notifying this
        # service's SSE stream. Old services may ignore the order parameter.
        try:
            async with asyncio.timeout(1):
                page = await self._client.read_json(
                    self._client._session_path(native, "/message"),
                    {"limit": "1", "order": "desc"},
                )
            if (
                isinstance(page, dict)
                and isinstance(page.get("cursor"), dict)
                and isinstance(page.get("data"), list)
                and len(page["data"]) == 1
            ):
                return self._message_id(page["data"][0]) not in (first_id, last_id)
        except (
            OpenCodeHTTPError,
            OpenCodeProtocolError,
            OpenCodeTransportError,
            OpenCodeIndexError,
            TimeoutError,
        ):
            pass
        return False

    def _project(self, message, native):
        return project_native_message(
            message,
            native_session_id=native,
            identity=self._index._identity,
            source=self._source,
            runtime_id=self._runtime_id,
            first_order_seq=0,
            revision=1,
        )

    async def _publish_undelivered(self, native, ticket, layout, guard, check_tail):
        """Advance a cold archive past any old ACKs before replaying them.

        A reconnect can erase the runtime cache halfway through a large
        import. The persistent index identifies candidates, never payloads.
        Only send a candidate on seeing its ID again in the native order.
        """

        def candidates(after_slot):
            guard()
            return deque(
                self._index.undelivered_page(
                    self._source, native, layout, after_slot=after_slot
                )
            )

        pending = candidates(-1)
        if not pending:
            return
        group = _ArchiveGroup(
            self._publisher, self.recent, native, ticket, guard, check_tail
        )
        async with aclosing(self._pages(native, ticket)) as pages:
            async for _, messages in pages:
                guard()
                await check_tail()
                for message in messages:
                    mid = self._message_id(message)
                    key, slot = pending[0]
                    if _native_hash(mid) != key:
                        continue
                    projection = self._project(message, native)
                    digest, cost = _fingerprint(projection)
                    await group.append(
                        mid,
                        projection,
                        (layout.session_id, key),
                        slot * MESSAGE_SLOT_WIDTH,
                        digest,
                        cost,
                    )
                    pending.popleft()
                    if not pending:
                        await group.flush()
                        pending = candidates(slot)
                        if not pending:
                            return
                await group.flush()
        # Missing IDs and order changes still go through the complete pass.

    async def _publish_priority(
        self, native, ticket, layout, messages, *, guard=None, check_tail=None
    ):
        recent = self.recent
        ids = [self._message_id(m) for m in messages]
        slots = self._index.acknowledged_slots(
            self._source, native, layout, [_native_hash(mid) for mid in ids]
        )
        for message, mid in zip(messages, ids, strict=True):
            self._check(ticket, native)
            if check_tail is not None:
                await check_tail()
            if guard is not None:
                guard()
            projection = self._project(message, native)
            key = (layout.session_id, _native_hash(mid))
            digest, _ = _fingerprint(projection)
            if recent.can_reuse(key, ticket.epoch, digest, slots, native, mid):
                continue
            recent.entries.pop(key, None)
            slot = self._index.message_slot(self._source, native, mid)
            receipt = await self._publisher.publish_message(
                native,
                mid,
                projection,
                ticket=ticket,
                guard=guard,
            )
            self._check(ticket, native)
            if not receipt.fully_accepted:
                raise OpenCodeIncompleteError()
            recent.remember(key, ticket.epoch, digest, slot, receipt)
            await asyncio.sleep(0)

    async def _publish_turns(self, native, ticket, layout, anchor, guard, check_tail):
        """Fill a range of recent turns using the cursor from the verified layout.

        Never use this extra read to infer absence or acknowledge a full scan.
        The regular second pass below still checks every ID and its order.
        """
        cursor, expected = anchor
        offset = 0
        async with aclosing(self._pages(native, ticket, cursor=cursor)) as pages:
            for _ in range(MAX_RECENT_SLOTS // RECENT_PAGE_MESSAGES):
                try:
                    _, messages = await anext(pages)
                except (StopAsyncIteration, OpenCodeIncompleteError):
                    guard()
                    return  # An expired optional cursor cannot block the full pass.
                guard()
                if not offset:
                    start = next(
                        (
                            i
                            for i, m in enumerate(messages)
                            if self._message_id(m) == expected[0]
                        ),
                        None,
                    )
                    if start is None or messages[start].get("type") != "user":
                        return
                    messages = messages[start:]
                messages = messages[: len(expected) - offset]
                if [self._message_id(m) for m in messages] != expected[
                    offset : offset + len(messages)
                ]:
                    return
                await self._publish_priority(
                    native,
                    ticket,
                    layout,
                    sorted(messages, key=lambda m: m.get("type") != "user"),
                    guard=guard,
                    check_tail=check_tail,
                )
                offset += len(messages)
                if offset == len(expected):
                    return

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
            turns = _RecentTurns()
            first_id = last_id = None
            async with aclosing(
                self._pages(native_session_id, ticket, scan=scan)
            ) as pages:
                async for cursor, messages in pages:
                    ids = [self._message_id(message) for message in messages]
                    self._index.append_layout_page(self._source, scan, ids)
                    if ids:
                        first_id = first_id or ids[0]
                        last_id = ids[-1]
                    for message, native_id in zip(messages, ids, strict=True):
                        layout_digest.update(bytes.fromhex(_native_hash(native_id)))
                        if self.recent is not None:
                            turns.observe(
                                cursor, native_id, message.get("type") == "user"
                            )
                    message = None
                    await asyncio.sleep(0)
                    self._check(ticket, native_session_id)
            self._check(ticket, native_session_id)
            layout = self._index.finish_layout(self._source, scan, complete=True)
            self._check(ticket, native_session_id)
            if self.recent is not None:
                # Runtime owners hold a per-session lock. Once staging is
                # complete, another session can open while this one backfills.
                await locks.aclose()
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

            loop = asyncio.get_running_loop()
            next_check = loop.time() + TAIL_CHECK_INTERVAL

            async def check_tail():
                nonlocal next_check
                if self.recent is None or last_id is None or loop.time() < next_check:
                    return
                read_guard()
                changed = await self._tail_changed(native_session_id, first_id, last_id)
                read_guard()
                next_check = loop.time() + TAIL_CHECK_INTERVAL
                if changed:
                    raise OpenCodeTailChanged()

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

            for anchor in turns.anchors():
                if anchor[0] == cursor:
                    # Reuse slices of the verified final page. Both ranges
                    # can start here, but their IDs never overlap.
                    start = ids.index(anchor[1][0])
                    await self._publish_priority(
                        native_session_id,
                        ticket,
                        layout,
                        messages[start : start + len(anchor[1])],
                        guard=read_guard,
                        check_tail=check_tail,
                    )
                else:
                    messages = ids = None
                    await self._publish_turns(
                        native_session_id,
                        ticket,
                        layout,
                        anchor,
                        read_guard,
                        check_tail,
                    )
            messages = ids = None

            archive = None
            if self.recent is not None and layout.observed_messages > MAX_RECENT_SLOTS:
                await self._publish_undelivered(
                    native_session_id, ticket, layout, read_guard, check_tail
                )
                archive = _ArchiveGroup(
                    self._publisher,
                    self.recent,
                    native_session_id,
                    ticket,
                    read_guard,
                    check_tail,
                )

            async with aclosing(self._pages(native_session_id, ticket)) as pages:
                async for _, messages in pages:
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
                        await check_tail()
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
                        projection = self._project(message, native_session_id)
                        representation_complete &= projection.complete
                        if recent is not None:
                            digest, cost = _fingerprint(projection)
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
                            if archive is not None:
                                attempted += 1
                                await archive.append(
                                    native_id, projection, key, slot, digest, cost
                                )
                                del projection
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
                    if archive is not None:
                        await archive.flush()
                        published, accepted = archive.published, archive.accepted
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
