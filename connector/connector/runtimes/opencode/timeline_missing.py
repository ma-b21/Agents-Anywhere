"""Hash-only whole-message hidden facts; no publication, receipts or replay."""

from __future__ import annotations

from dataclasses import dataclass, field

from connector.runtime_protocol import RuntimeTimelineItem
from connector.runtimes.opencode.timeline_index import (
    _HEX,
    MAX_ORDER_SEQ,
    MESSAGE_SLOT_WIDTH,
    LayoutCommit,
    OpenCodeIndexError,
    TimelineIndex,
)
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_wire import canonical_missing_item


@dataclass(frozen=True, slots=True)
class PreparedMissingMessage:
    session_id: str
    native_message_hash: str
    generation: str
    incarnation: str
    layout_revision: int
    revision: int
    first_order_seq: int
    canonical_bytes: int
    layout: LayoutCommit = field(repr=False)
    items: tuple[RuntimeTimelineItem, ...] = field(repr=False)


def _missing_base(index, conn, head, source, session_id, layout, native_hash):
    """Original layout capability plus one absence fact, not a session audit."""
    index._layout_commit(conn, head, source, session_id, layout)
    message = conn.execute(
        "SELECT m.slot,p.layout_revision,p.present FROM messages m "
        "LEFT JOIN presence p ON p.session=m.session AND p.native=m.native "
        "WHERE m.session=? AND m.native=?",
        (session_id, native_hash),
    ).fetchone()
    if message is None:
        raise OpenCodeIndexError("layout")
    if (
        type(message["slot"]) is not int
        or not 0
        <= message["slot"] * MESSAGE_SLOT_WIDTH
        <= MAX_ORDER_SEQ - MESSAGE_SLOT_WIDTH + 1
        or type(message["layout_revision"]) is not int
        or message["layout_revision"] != layout.revision
        or type(message["present"]) is not int
        or message["present"] not in (0, 1)
    ):
        raise OpenCodeIndexError()
    if message["present"] != 0:
        raise OpenCodeIndexError("layout")
    return message["slot"] * MESSAGE_SLOT_WIDTH


class MissingMessageLedger:
    """One index owner; caller holds the index-wide history lock.

    The coordinator must enumerate through missing_message_page (full coverage
    validation), finish both native traversals with matching ID digest/count and
    retain the original source/window before publishing. This helper validates
    only the original layout capability and target rows; it does not certify an
    atomic native snapshot or grant permission to publish/clear dirty.
    """

    def __init__(self, index: TimelineIndex, *, runtime_id: str):
        self._index = index
        self._runtime_id = runtime_id

    def prepare(
        self, source, native_session_id, layout, native_message_hash
    ) -> PreparedMissingMessage | None:
        session_id = self._index._session(source, native_session_id)
        if not isinstance(native_message_hash, str) or not _HEX.fullmatch(
            native_message_hash
        ):
            raise OpenCodeIndexError("layout")

        def prepare(conn, head):
            base = _missing_base(
                self._index, conn, head, source, session_id, layout, native_message_hash
            )
            rows = conn.execute(
                "SELECT item,slot,digest,revision,hidden FROM parts "
                "WHERE session=? AND native=? ORDER BY slot LIMIT ?",
                (session_id, native_message_hash, MESSAGE_SLOT_WIDTH + 1),
            ).fetchall()
            if not rows:
                return None  # No published/prepared AA identity to hide.
            if len(rows) > MESSAGE_SLOT_WIDTH or rows[0]["slot"] != 0:
                raise OpenCodeIndexError()
            seen, prior = set(), -1
            for row in rows:
                if (
                    not isinstance(row["item"], str)
                    or not _HEX.fullmatch(row["item"])
                    or row["item"] in seen
                    or type(row["slot"]) is not int
                    or not prior < row["slot"] < MESSAGE_SLOT_WIDTH
                    or not isinstance(row["digest"], str)
                    or not _HEX.fullmatch(row["digest"])
                    or type(row["revision"]) is not int
                    or not 1 <= row["revision"] <= head["revision"]
                    or type(row["hidden"]) is not int
                    or row["hidden"] not in (0, 1)
                ):
                    raise OpenCodeIndexError()
                seen.add(row["item"])
                prior = row["slot"]
            # Hash-only facts cannot rederive the native root ID. The trusted
            # saved root slot, not a fabricated native ID, anchors these items.
            revision = self._index._next_revision(conn, head)
            output, updates, total = [], [], 2
            for row in rows:
                item = canonical_missing_item(
                    "opencode-item-" + row["item"],
                    native_message_hash=native_message_hash,
                    native_session_id=native_session_id,
                    identity=self._index._identity,
                    source=source,
                    runtime_id=self._runtime_id,
                    order_seq=base + row["slot"],
                    revision=revision,
                )
                total = PartLedger._add(output, item, total)
                updates.append((PartLedger._digest(item), revision, row["item"]))
            # Construct/validate the whole bounded result before changing facts.
            conn.executemany(
                "UPDATE parts SET digest=?,revision=?,hidden=1 WHERE item=?", updates
            )
            return PreparedMissingMessage(
                session_id,
                native_message_hash,
                source.generation,
                head["incarnation"],
                layout.revision,
                revision,
                base,
                total,
                layout,
                tuple(output),
            )

        result = self._index._execute(source, prepare)
        if result is not None:
            self._index._floor(source, result.revision)
        return result
