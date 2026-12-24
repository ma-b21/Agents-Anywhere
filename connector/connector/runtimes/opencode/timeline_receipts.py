"""Bounded timeline intent/Server-receipt facts, never a replayable payload log."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field

from connector.runtime_protocol.ingest_receipt import IngestUnitReceipt
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.timeline_batches import (
    TimelineBatch,
    plan_message_batches,
)
from connector.runtimes.opencode.timeline_index import (
    _HEX,
    _SESSION,
    MAX_ORDER_SEQ,
    MESSAGE_SLOT_WIDTH,
    OpenCodeIndexError,
    TimelineIndex,
    _native_hash,
    _validate_receipt_row,
)
from connector.runtimes.opencode.timeline_parts import PreparedMessage


@dataclass(frozen=True, slots=True)
class TimelineReceiptAttempt:
    generation: str
    incarnation: str
    token: str
    session_id: str
    native_message_hash: str
    batches: tuple[TimelineBatch, ...] = field(repr=False)


def _accepted(receipts, batch):
    return accepted_timeline_units(receipts, len(batch.units))


def accepted_timeline_units(receipts, expected):
    """Validate the entire indexed response before applying any part of it."""
    if not isinstance(receipts, tuple) or len(receipts) != expected:
        raise OpenCodeProtocolError()
    accepted = set()
    for i, receipt in enumerate(receipts):
        if (
            not isinstance(receipt, IngestUnitReceipt)
            or type(receipt.index) is not int
            or receipt.index != i
            or receipt.method != "timeline.sync"
            or type(receipt.accepted) is not bool
            or (receipt.accepted and receipt.rejection_code is not None)
            or (
                not receipt.accepted
                and (
                    not isinstance(receipt.rejection_code, str)
                    or not 1 <= len(receipt.rejection_code) <= 128
                    or not receipt.rejection_code.isascii()
                    or any(
                        not (char.isalnum() or char in "_.-")
                        for char in receipt.rejection_code
                    )
                )
            )
        ):
            raise OpenCodeProtocolError()
        if receipt.accepted:
            accepted.add(i)
    return frozenset(accepted)


class TimelineReceiptJournal:
    """One synchronous owner, one active memory-only attempt (<=4 MiB of plans).

    The caller fences the native read/window before preparation, before sending
    and after receipts. This class sends nothing and never clears a window or
    skips a re-read based on disk facts. Server-receipt-accepted is NOT a promise
    of native completeness, frontend delivery or universal durable ingestion.
    """

    def __init__(self, index: TimelineIndex, *, runtime_id: str):
        self._index = index
        self._runtime_id = runtime_id
        self._active: TimelineReceiptAttempt | None = None
        self._consumed: set[int] = set()

    def abandon(self, attempt: TimelineReceiptAttempt) -> None:
        """Release memory only. Pending disk intent remains unacknowledged."""
        if attempt is self._active:
            self._active = None
            self._consumed.clear()

    @staticmethod
    def _row(conn, head, attempt, ref, wire):
        row = conn.execute(
            "SELECT p.session,p.native,p.item,p.slot,p.revision AS part_revision,"
            "p.digest AS part_digest,p.hidden,m.slot AS message_slot,"
            "r.item AS receipt_item,r.attempt,r.batch,r.pending_revision,"
            "r.pending_digest,r.accepted_revision,r.accepted_digest "
            "FROM parts p LEFT JOIN messages m ON m.session=p.session AND m.native=p.native "
            "LEFT JOIN receipts r ON r.item=p.item WHERE p.item=?",
            (ref.item_id.removeprefix("opencode-item-"),),
        ).fetchone()
        if row is None:
            return None
        if (
            not isinstance(row["session"], str)
            or not _SESSION.fullmatch(row["session"])
            or not isinstance(row["native"], str)
            or not _HEX.fullmatch(row["native"])
            or type(row["slot"]) is not int
            or not 0 <= row["slot"] < MESSAGE_SLOT_WIDTH
            or type(row["message_slot"]) is not int
            or not 0
            <= row["message_slot"] * MESSAGE_SLOT_WIDTH
            <= MAX_ORDER_SEQ - MESSAGE_SLOT_WIDTH + 1
            or type(row["part_revision"]) is not int
            or not 1 <= row["part_revision"] <= head["revision"]
            or not isinstance(row["part_digest"], str)
            or not _HEX.fullmatch(row["part_digest"])
            or type(row["hidden"]) is not int
            or row["hidden"] not in (0, 1)
        ):
            raise OpenCodeIndexError()
        if row["receipt_item"] is not None:
            _validate_receipt_row(row, head)
        if (
            row["session"] != attempt.session_id
            or row["native"] != attempt.native_message_hash
            or row["part_revision"] != ref.revision
            or row["part_digest"] != ref.digest
            or row["message_slot"] * MESSAGE_SLOT_WIDTH + row["slot"]
            != wire["orderSeq"]
            or row["hidden"] != int(wire["content"]["opencodeProjection"]["hidden"])
        ):
            return None
        return row

    def prepare_message(
        self, source, native_session_id, native_message_id, prepared: PreparedMessage
    ) -> TimelineReceiptAttempt:
        self._active = None
        self._consumed.clear()
        self._index._check(source)
        batches = plan_message_batches(
            prepared,
            identity=self._index._identity,
            source=source,
            native_session_id=native_session_id,
            runtime_id=self._runtime_id,
        )
        native_hash = _native_hash(native_message_id)
        if (
            batches[0].notifications()[0]["params"]["items"][0]["source"]["itemId"]
            != native_message_id
        ):
            raise OpenCodeProtocolError()
        token = secrets.token_hex(16)

        def prepare(conn, head):
            if head["version"] not in (3, 4):
                raise OpenCodeIndexError()
            attempt = TimelineReceiptAttempt(
                source.generation,
                head["incarnation"],
                token,
                prepared.session_id,
                native_hash,
                batches,
            )
            updates = []
            for batch in batches:
                for refs, unit in zip(batch.units, batch.notifications(), strict=True):
                    for ref, wire in zip(refs, unit["params"]["items"], strict=True):
                        if self._row(conn, head, attempt, ref, wire) is None:
                            raise OpenCodeIndexError("layout")
                        updates.append(
                            (
                                ref.item_id.removeprefix("opencode-item-"),
                                token,
                                batch.digest,
                                ref.revision,
                                ref.digest,
                            )
                        )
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

    def acknowledge(
        self, source, attempt, batch_index, receipts
    ) -> frozenset[int] | None:
        """Accepted notification indices; empty=all rejected, None=stale.

        Every response is fully validated before any storage mutation. A partial
        response consumes this batch too; retry requires fresh native calibration.
        """
        self._index._check(source)
        if (
            attempt is not self._active
            or not isinstance(attempt, TimelineReceiptAttempt)
            or attempt.generation != source.generation
            or type(batch_index) is not int
            or not 0 <= batch_index < len(attempt.batches)
            or batch_index in self._consumed
        ):
            return None
        batch = attempt.batches[batch_index]
        accepted = _accepted(receipts, batch)

        def acknowledge(conn, head):
            if (
                head["version"] not in (3, 4)
                or head["incarnation"] != attempt.incarnation
            ):
                return None
            updates = []
            for i, (refs, unit) in enumerate(
                zip(batch.units, batch.notifications(), strict=True)
            ):
                for ref, wire in zip(refs, unit["params"]["items"], strict=True):
                    row = self._row(conn, head, attempt, ref, wire)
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

        try:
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
