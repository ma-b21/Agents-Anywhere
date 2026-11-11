"""Bounded, durable part slots and current projection facts; never a payload log."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace

from connector.runtime_protocol import RuntimeTimelineItem
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.timeline import (
    MAX_MESSAGE_PARTS,
    MAX_PROJECTED_MESSAGE_BYTES,
    MessageProjection,
    _copy_content,
    _TooLarge,
    message_item_id,
)
from connector.runtimes.opencode.timeline_index import (
    _HEX,
    MAX_ORDER_SEQ,
    MESSAGE_SLOT_WIDTH,
    OpenCodeIndexError,
    TimelineIndex,
    _native_hash,
)
from connector.runtimes.opencode.timeline_wire import (
    PROJECTION_CONTENT_KEY,
    canonical_hidden_item,
    canonical_timeline_item,
)


@dataclass(frozen=True, slots=True)
class PreparedMessage:
    session_id: str
    revision: int
    items: tuple[RuntimeTimelineItem, ...]
    representation_complete: bool
    tombstone_count: int
    canonical_bytes: int


class PartLedger:
    """Shares TimelineIndex's single-owner transactions and source binding.

    Call only after native reads and event-window fences. Recheck the window
    before publication and after receipts. A successful prepare stores local
    facts, NOT Server acceptance. Rebase must re-read/re-publish even unchanged
    digests; these rows are never an ACK journal or a replayable payload outbox.
    """

    def __init__(self, index: TimelineIndex, *, runtime_id: str):
        self._index = index
        self._identity = index._identity
        self._runtime_id = runtime_id

    @staticmethod
    def _add(items, item, size):
        too_large = False
        try:
            _, encoded = _copy_content(asdict(item), limit=128 * 1024)
        except _TooLarge:
            too_large = True
        if too_large:
            raise OpenCodeIndexError("capacity")
        size += encoded + bool(items)
        if size > MAX_PROJECTED_MESSAGE_BYTES or len(items) >= MESSAGE_SLOT_WIDTH:
            raise OpenCodeIndexError("capacity")
        items.append(item)
        return size

    @staticmethod
    def _digest(item):
        value = asdict(item)
        del value["revision"]
        return hashlib.sha256(
            json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    def prepare_message(self, source, native_session_id, native_message_id, projection):
        return self._prepare_message(
            source,
            native_session_id,
            native_message_id,
            projection,
            existing_only=False,
        )

    def prepare_existing_message(
        self, source, native_session_id, native_message_id, projection
    ):
        """Constrain local slot updates, NOT authorize live/canonical publication.

        Requires the existing unchanged root and exact saved ordering. Unknown
        parts and hidden non-root rows are refused atomically; omissions never
        tombstone. The caller still owns source/window/layout/owner fences,
        content freshness and strict Server receipts. Nothing here proves ACK.
        """
        return self._prepare_message(
            source, native_session_id, native_message_id, projection, existing_only=True
        )

    def _prepare_message(
        self,
        source,
        native_session_id,
        native_message_id,
        projection,
        *,
        existing_only,
        previews=None,
    ):
        session_id = self._index._session(source, native_session_id)
        native_hash = _native_hash(native_message_id)
        if (
            not isinstance(projection, MessageProjection)
            or type(projection.complete) is not bool
            or not isinstance(projection.items, tuple)
            or not 1 <= len(projection.items) <= MAX_MESSAGE_PARTS + 1
            or existing_only
            and projection.complete
        ):
            raise OpenCodeProtocolError()
        root_id = message_item_id(session_id, native_message_id, "message", 0)
        converted, size, seen, orders = [], 2, set(), set()
        args = {
            "identity": self._identity,
            "source": source,
            "native_session_id": native_session_id,
            "runtime_id": self._runtime_id,
        }
        for item in projection.items:
            canonical = canonical_timeline_item(item, **args)
            if previews is not None and canonical.id in previews:
                from connector.runtimes.opencode.live_preview import attach_live_preview

                canonical = attach_live_preview(canonical, previews[canonical.id])
            if (
                item.source["messageId"] != native_message_id
                or canonical.id in seen
                or canonical.order_seq in orders
                or (
                    projection.complete
                    and canonical.content[PROJECTION_CONTENT_KEY]["partial"]
                )
            ):
                raise OpenCodeProtocolError()
            seen.add(canonical.id)
            orders.add(canonical.order_seq)
            size = self._add(converted, canonical, size)
        # Every projection has exactly one stable root. Array indexes/next_order_seq
        # are deliberately not used as durable part identities or ordering slots.
        if converted[0].id != root_id or root_id not in seen:
            raise OpenCodeProtocolError()

        def prepare(conn, head):
            if head["version"] not in (3, 4):
                raise OpenCodeIndexError()
            message = conn.execute(
                "SELECT slot FROM messages WHERE session=? AND native=?",
                (session_id, native_hash),
            ).fetchone()
            if message is None:
                raise OpenCodeIndexError("layout")
            if (
                type(message[0]) is not int
                or message[0] < 0
                or (message[0] + 1) * MESSAGE_SLOT_WIDTH - 1 > MAX_ORDER_SEQ
            ):
                raise OpenCodeIndexError()
            base = message[0] * MESSAGE_SLOT_WIDTH
            rows = conn.execute(
                "SELECT * FROM parts WHERE session=? AND native=? ORDER BY slot",
                (session_id, native_hash),
            ).fetchall()
            if len(rows) > MESSAGE_SLOT_WIDTH or (
                rows
                and (
                    rows[0]["slot"] != 0
                    or rows[0]["item"] != root_id.removeprefix("opencode-item-")
                )
            ):
                raise OpenCodeIndexError()
            for row in rows:
                if (
                    not isinstance(row["item"], str)
                    or not _HEX.fullmatch(row["item"])
                    or not isinstance(row["digest"], str)
                    or not _HEX.fullmatch(row["digest"])
                    or type(row["slot"]) is not int
                    or not 0 <= row["slot"] < MESSAGE_SLOT_WIDTH
                    or type(row["revision"]) is not int
                    or not 1 <= row["revision"] <= head["revision"]
                    or type(row["hidden"]) is not int
                    or row["hidden"] not in (0, 1)
                ):
                    raise OpenCodeIndexError()
            incoming_keys = [
                item.id.removeprefix("opencode-item-") for item in converted
            ]
            for offset in range(0, len(incoming_keys), 100):
                keys = incoming_keys[offset : offset + 100]
                for row in conn.execute(
                    f"SELECT session,native FROM parts WHERE item IN ({','.join('?' for _ in keys)})",
                    keys,
                ):
                    if row["session"] != session_id or row["native"] != native_hash:
                        raise OpenCodeIndexError()
            known = {row["item"]: row for row in rows}
            tail = rows[-1]["slot"] if rows else -1
            prior, added, new_seen = -1, 0, False
            for item in converted:
                row = known.get(item.id.removeprefix("opencode-item-"))
                if existing_only:
                    if row is None or item.order_seq != base + row["slot"]:
                        raise OpenCodeIndexError("layout")
                    if item.id == root_id:
                        # A normal assistant's root is deliberately hidden. It
                        # must remain byte-for-byte the saved projection (except
                        # revision), including a visible native error/gap root.
                        if (
                            self._digest(item) != row["digest"]
                            or int(item.content[PROJECTION_CONTENT_KEY]["hidden"])
                            != row["hidden"]
                        ):
                            raise OpenCodeIndexError("layout")
                    elif (
                        row["hidden"] or item.content[PROJECTION_CONTENT_KEY]["hidden"]
                    ):
                        raise OpenCodeIndexError("layout")
                if row is None:
                    new_seen = True
                    added += 1
                elif new_seen or row["slot"] <= prior:
                    raise OpenCodeIndexError("layout")
                else:
                    prior = row["slot"]
            if added and (
                tail + added >= MESSAGE_SLOT_WIDTH
                or conn.execute("SELECT COUNT(*) FROM parts").fetchone()[0] + added
                > self._index.limits.max_parts
            ):
                raise OpenCodeIndexError("capacity")
            revision = self._index._next_revision(conn, head)
            output, updates, total, tombstones = [], [], 2, 0
            for item in converted:
                key = item.id.removeprefix("opencode-item-")
                row = known.get(key)
                if row is None:
                    tail += 1
                slot = row["slot"] if row is not None else tail
                prepared = replace(item, order_seq=base + slot, revision=revision)
                total = self._add(output, prepared, total)
                updates.append(
                    (
                        session_id,
                        native_hash,
                        key,
                        slot,
                        self._digest(prepared),
                        revision,
                        int(prepared.content[PROJECTION_CONTENT_KEY]["hidden"]),
                    )
                )
            if projection.complete:
                for row in rows:
                    item_id = "opencode-item-" + row["item"]
                    if item_id in seen:
                        continue
                    # The row was resolved under this exact source/AA/native
                    # message, not supplied as an arbitrary caller hide target.
                    hidden = canonical_hidden_item(
                        item_id,
                        native_message_id=native_message_id,
                        order_seq=base + row["slot"],
                        revision=revision,
                        **args,
                    )
                    total = self._add(output, hidden, total)
                    tombstones += 1
                    updates.append(
                        (
                            session_id,
                            native_hash,
                            row["item"],
                            row["slot"],
                            self._digest(hidden),
                            revision,
                            1,
                        )
                    )
            conn.executemany(
                "INSERT INTO parts VALUES(?,?,?,?,?,?,?) ON CONFLICT(item) DO UPDATE SET "
                "digest=excluded.digest,revision=excluded.revision,hidden=excluded.hidden",
                updates,
            )
            return PreparedMessage(
                session_id,
                revision,
                tuple(sorted(output, key=lambda item: item.order_seq)),
                projection.complete,
                tombstones,
                total,
            )

        result = self._index._execute(source, prepare)
        self._index._floor(source, result.revision)
        return result
