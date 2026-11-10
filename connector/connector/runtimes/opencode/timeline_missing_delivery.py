"""Dedicated hash-only hidden plans and receipt facts; no publisher or replay."""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass, field

from connector.runtime_protocol import RuntimeTimelineItem
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import MAX_SAFE_INTEGER
from connector.runtimes.opencode.timeline import (
    MAX_PROJECTED_MESSAGE_BYTES,
    _copy_content,
)
from connector.runtimes.opencode.timeline_batches import (
    TimelineBatch,
    TimelineBatchItem,
    _plan_records,
)
from connector.runtimes.opencode.timeline_index import (
    _HEX,
    MAX_ORDER_SEQ,
    MESSAGE_SLOT_WIDTH,
    LayoutCommit,
    OpenCodeIndexError,
    _uuid,
)
from connector.runtimes.opencode.timeline_missing import (
    PreparedMissingMessage,
    _missing_base,
)
from connector.runtimes.opencode.timeline_parts import PartLedger
from connector.runtimes.opencode.timeline_receipts import (
    TimelineReceiptJournal,
    _accepted,
)
from connector.runtimes.opencode.timeline_wire import (
    PROJECTION_CONTENT_KEY,
    canonical_missing_item,
)
from connector.server.runtime_host import _timeline_item_payload


def plan_missing_batches(
    prepared, *, identity, source, native_session_id, runtime_id
) -> tuple[TimelineBatch, ...]:
    """Shape/internal consistency only; journal must resolve ledger authority."""
    session_id = identity.session_id(source, native_session_id)
    if (
        not isinstance(prepared, PreparedMissingMessage)
        or prepared.session_id != session_id
        or prepared.generation != source.generation
        or not isinstance(prepared.native_message_hash, str)
        or not _HEX.fullmatch(prepared.native_message_hash)
        or not _uuid(prepared.incarnation)
        or not isinstance(prepared.layout, LayoutCommit)
        or prepared.layout.session_id != session_id
        or prepared.layout.generation != prepared.generation
        or prepared.layout.incarnation != prepared.incarnation
        or type(prepared.layout_revision) is not int
        or type(prepared.layout.revision) is not int
        or prepared.layout_revision != prepared.layout.revision
        or type(prepared.layout.observed_messages) is not int
        or not 0 <= prepared.layout.observed_messages <= 100000
        or type(prepared.revision) is not int
        or not 1 <= prepared.layout_revision < prepared.revision <= MAX_SAFE_INTEGER
        or type(prepared.first_order_seq) is not int
        or prepared.first_order_seq % MESSAGE_SLOT_WIDTH
        or not 0 <= prepared.first_order_seq <= MAX_ORDER_SEQ - MESSAGE_SLOT_WIDTH + 1
        or not isinstance(prepared.items, tuple)
        or not 1 <= len(prepared.items) <= MESSAGE_SLOT_WIDTH
        or type(prepared.canonical_bytes) is not int
        or not 2 <= prepared.canonical_bytes <= MAX_PROJECTED_MESSAGE_BYTES
    ):
        raise OpenCodeProtocolError()
    seen, prior, records, total = set(), prepared.first_order_seq - 1, [], 2
    for item in prepared.items:
        if (
            not isinstance(item, RuntimeTimelineItem)
            or not isinstance(item.id, str)
            or item.id in seen
            or type(item.order_seq) is not int
            or not prior
            < item.order_seq
            < prepared.first_order_seq + MESSAGE_SLOT_WIDTH
            or (not records and item.order_seq != prepared.first_order_seq)
            or type(item.revision) is not int
            or item.revision != prepared.revision
            or item.session_id != session_id
            or item.turn_id is not None
            or item.metadata != {}
            or (item.type, item.status, item.role) != ("system", "done", "system")
            or not isinstance(item.source, dict)
            or not isinstance(item.content, dict)
            or item.content.keys() != {"kind", "text", PROJECTION_CONTENT_KEY}
        ):
            raise OpenCodeProtocolError()
        expected = canonical_missing_item(
            item.id,
            native_message_hash=prepared.native_message_hash,
            native_session_id=native_session_id,
            identity=identity,
            source=source,
            runtime_id=runtime_id,
            order_seq=item.order_seq,
            revision=prepared.revision,
        )
        flags = item.content[PROJECTION_CONTENT_KEY]
        if (
            item.source != expected.source
            or item.content != expected.content
            or not isinstance(flags, dict)
            or type(flags.get("version")) is not int
            or flags.get("hidden") is not True
            or flags.get("partial") is not False
            or item.content_hash != expected.content_hash
        ):
            raise OpenCodeProtocolError()
        # Encode detached, fixed-shape values, never arbitrary caller content.
        _, canonical_size = _copy_content(asdict(expected), limit=128 * 1024)
        total += canonical_size + bool(records)
        if total > MAX_PROJECTED_MESSAGE_BYTES:
            raise OpenCodeProtocolError()
        wire, size = _copy_content(_timeline_item_payload(expected), limit=128 * 1024)
        records.append(
            (
                wire,
                size,
                TimelineBatchItem(item.id, item.revision, PartLedger._digest(expected)),
            )
        )
        seen.add(item.id)
        prior = item.order_seq
    if total != prepared.canonical_bytes:
        raise OpenCodeProtocolError()
    batches = _plan_records(
        records,
        {
            "runtime": "opencode",
            "runtimeId": runtime_id,
            "sessionId": session_id,
            "externalSessionId": native_session_id,
            "complete": False,
        },
    )
    identity.assert_current(source)
    return batches


@dataclass(frozen=True, slots=True)
class MissingMessageReceiptAttempt:
    generation: str
    incarnation: str
    token: str
    session_id: str
    native_message_hash: str
    first_order_seq: int
    layout: LayoutCommit = field(repr=False)
    batches: tuple[TimelineBatch, ...] = field(repr=False)


class MissingMessageReceiptJournal:
    """Independent memory attempt; shared receipt CAS prevents cross-path ACKs.

    Caller owns index-wide history/publication locks, native reread and original
    window fences. Acknowledgement is neither native completeness nor delivery
    to a frontend. No stored payload is replayable after restart.
    """

    def __init__(self, index, *, runtime_id):
        self._index = index
        self._runtime_id = runtime_id
        self._active: MissingMessageReceiptAttempt | None = None
        self._consumed: set[int] = set()

    def abandon(self, attempt):
        if attempt is self._active:
            self._active = None
            self._consumed.clear()

    def _facts(self, conn, head, source, attempt):
        base = _missing_base(
            self._index,
            conn,
            head,
            source,
            attempt.session_id,
            attempt.layout,
            attempt.native_message_hash,
        )
        count = sum(len(unit) for batch in attempt.batches for unit in batch.units)
        if (
            head["incarnation"] != attempt.incarnation
            or base != attempt.first_order_seq
            or conn.execute(
                "SELECT COUNT(*) FROM parts WHERE session=? AND native=?",
                (attempt.session_id, attempt.native_message_hash),
            ).fetchone()[0]
            != count
        ):
            return False
        # Verify the complete set, including other batches, not just the ACKed
        # subset. A native restore/new part cannot leave an older hide authorized.
        for batch in attempt.batches:
            for refs, unit in zip(batch.units, batch.notifications(), strict=True):
                for ref, wire in zip(refs, unit["params"]["items"], strict=True):
                    if (
                        TimelineReceiptJournal._row(conn, head, attempt, ref, wire)
                        is None
                    ):
                        return False
        return True

    def prepare(self, source, native_session_id, prepared):
        self._active = None
        self._consumed.clear()
        self._index._check(source)
        batches = plan_missing_batches(
            prepared,
            identity=self._index._identity,
            source=source,
            native_session_id=native_session_id,
            runtime_id=self._runtime_id,
        )
        token = secrets.token_hex(16)

        def prepare(conn, head):
            attempt = MissingMessageReceiptAttempt(
                source.generation,
                prepared.incarnation,
                token,
                prepared.session_id,
                prepared.native_message_hash,
                prepared.first_order_seq,
                prepared.layout,
                batches,
            )
            if not self._facts(conn, head, source, attempt):
                raise OpenCodeIndexError("layout")
            updates = [
                (
                    ref.item_id.removeprefix("opencode-item-"),
                    token,
                    batch.digest,
                    ref.revision,
                    ref.digest,
                )
                for batch in batches
                for unit in batch.units
                for ref in unit
            ]
            revision = self._index._next_revision(conn, head)
            conn.executemany(
                "INSERT INTO receipts(item,attempt,batch,pending_revision,pending_digest) "
                "VALUES(?,?,?,?,?) ON CONFLICT(item) DO UPDATE SET attempt=excluded.attempt,"
                "batch=excluded.batch,pending_revision=excluded.pending_revision,"
                "pending_digest=excluded.pending_digest",
                updates,
            )
            return attempt, revision

        attempt, revision = self._index._execute(source, prepare)
        self._index._floor(source, revision)
        self._active = attempt
        return attempt

    def acknowledge(self, source, attempt, batch_index, receipts):
        """Accepted notification indices; None means stale, never empty success."""
        if (
            attempt is not self._active
            or not isinstance(attempt, MissingMessageReceiptAttempt)
            or attempt.generation != source.generation
            or type(batch_index) is not int
            or not 0 <= batch_index < len(attempt.batches)
            or batch_index in self._consumed
        ):
            return None
        batch = attempt.batches[batch_index]
        try:
            self._index._check(source)
            accepted = _accepted(receipts, batch)

            def acknowledge(conn, head):
                try:
                    current = self._facts(conn, head, source, attempt)
                except OpenCodeIndexError as exc:
                    if exc.reason != "layout":
                        raise
                    return None
                if not current:
                    return None
                updates = []
                for i, (refs, unit) in enumerate(
                    zip(batch.units, batch.notifications(), strict=True)
                ):
                    for ref, wire in zip(refs, unit["params"]["items"], strict=True):
                        row = TimelineReceiptJournal._row(
                            conn, head, attempt, ref, wire
                        )
                        if (
                            row is None
                            or row["receipt_item"] is None
                            or row["attempt"] != attempt.token
                            or row["batch"] != batch.digest
                            or row["pending_revision"] != ref.revision
                            or row["pending_digest"] != ref.digest
                        ):
                            return None
                        if i in accepted:
                            updates.append((ref.revision, ref.digest, row["item"]))
                revision = self._index._next_revision(conn, head) if updates else None
                conn.executemany(
                    "UPDATE receipts SET accepted_revision=?,accepted_digest=?,attempt=NULL,"
                    "batch=NULL,pending_revision=NULL,pending_digest=NULL WHERE item=?",
                    updates,
                )
                return (revision,)

            result = self._index._execute(source, acknowledge)
            if result is not None and result[0] is not None:
                self._index._floor(source, result[0])
        except BaseException:
            self.abandon(attempt)
            raise
        if result is None:
            self.abandon(attempt)
            return None
        self._consumed.add(batch_index)
        if len(self._consumed) == len(attempt.batches):
            self.abandon(attempt)
        return accepted
