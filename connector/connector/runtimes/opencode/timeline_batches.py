"""Pure, bounded plans for strict timeline ingestion; not a publisher or ACK log."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from connector.runtime_protocol import RuntimeTimelineItem, timeline_content_hash
from connector.runtime_protocol.ingest_receipt import (
    MAX_STRICT_INGEST_BYTES,
    MAX_STRICT_INGEST_ITEMS,
    IngestReceiptProtocolError,
    strict_ingest_request,
)
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import MAX_SAFE_INTEGER
from connector.runtimes.opencode.sessions import _text
from connector.runtimes.opencode.timeline import (
    MAX_PROJECTED_MESSAGE_BYTES,
    _copy_content,
    _TooLarge,
    message_item_id,
)
from connector.runtimes.opencode.timeline_index import MAX_ORDER_SEQ, MESSAGE_SLOT_WIDTH
from connector.runtimes.opencode.timeline_parts import PartLedger, PreparedMessage
from connector.runtimes.opencode.timeline_wire import _GAPS, PROJECTION_CONTENT_KEY
from connector.server.runtime_host import _timeline_item_payload

MAX_TIMELINE_ITEMS = 100
MAX_TIMELINE_BYTES = 500 * 1024
# The pinned Server model adds nullable timestamps/source fields, and drops
# runtimeId. This conservative per-item allowance is checked by real-model tests.
SERVER_ITEM_HEADROOM = 256
MAX_PLAN_BYTES = 4 * 1024 * 1024
_PREFIX = b'{"notifications":['
_SUFFIX = b"]}"
_ID = re.compile(r"opencode-item-[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class TimelineBatchItem:
    item_id: str
    revision: int
    digest: str


@dataclass(frozen=True, slots=True)
class TimelineBatch:
    payload: bytes
    units: tuple[tuple[TimelineBatchItem, ...], ...]

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()

    def notifications(self) -> list[dict]:
        """Fresh objects for the Host; mutation cannot change the plan/ACK map."""
        return json.loads(self.payload)["notifications"]


def _encode(value):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def plan_message_batches(
    prepared: PreparedMessage, *, identity, source, native_session_id, runtime_id
) -> tuple[TimelineBatch, ...]:
    """Freeze one prepared message, not permission to publish or to hide IDs.

    Caller owns ledger provenance, source/window fences, receipt persistence,
    scheduling/fairness and one request in flight. Never persist/replay these
    payload bytes or infer an ACK from a successfully constructed plan.
    """
    session_id = identity.session_id(source, native_session_id)
    _text(runtime_id, limit=128)
    if (
        not _text(native_session_id).startswith("ses")
        or not isinstance(prepared, PreparedMessage)
        or prepared.session_id != session_id
        or type(prepared.revision) is not int
        or not 1 <= prepared.revision <= MAX_SAFE_INTEGER
        or not isinstance(prepared.items, tuple)
        or not 1 <= len(prepared.items) <= MESSAGE_SLOT_WIDTH
        or type(prepared.representation_complete) is not bool
        or type(prepared.tombstone_count) is not int
        or not 0 <= prepared.tombstone_count < len(prepared.items)
        or type(prepared.canonical_bytes) is not int
        or not 2 <= prepared.canonical_bytes <= MAX_PROJECTED_MESSAGE_BYTES
    ):
        raise OpenCodeProtocolError()

    records, seen, prior, total, native_message, tombstones = [], set(), -1, 2, None, 0
    message_base = None
    for item in prepared.items:
        if (
            not isinstance(item, RuntimeTimelineItem)
            or not isinstance(item.id, str)
            or not _ID.fullmatch(item.id)
            or item.id in seen
            or not isinstance(item.content_hash, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", item.content_hash) is None
            or item.session_id != session_id
            or item.revision != prepared.revision
            or type(item.revision) is not int
            or type(item.order_seq) is not int
            or not prior < item.order_seq <= MAX_ORDER_SEQ
            or item.turn_id is not None
            or item.metadata != {}
            or not isinstance(item.content, dict)
            or not isinstance(item.type, str)
            or item.type not in {"message", "tool", "system"}
            or not isinstance(item.status, str)
            or item.status
            not in {
                "pending",
                "running",
                "waiting_approval",
                "done",
                "failed",
                "cancelled",
                "interrupted",
            }
            or item.role not in ("user", "assistant", "system", "tool")
            or not isinstance(item.source, dict)
            or item.source.keys() - {"clientMessageId"}
            != {"runtime", "runtimeId", "sessionId", "itemId", "itemType", "derivedKey"}
            or item.source["runtime"] != "opencode"
            or item.source["runtimeId"] != runtime_id
            or item.source["sessionId"] != native_session_id
        ):
            raise OpenCodeProtocolError()
        message_id = _text(item.source["itemId"])
        if not message_id.startswith("msg_"):
            raise OpenCodeProtocolError()
        client_id = (
            identity.controls.client_id(
                source.generation, native_session_id, message_id
            )
            if item.role == "user"
            else None
        )
        if item.source.get("clientMessageId") != client_id or (
            "clientMessageId" in item.source and client_id is None
        ):
            raise OpenCodeProtocolError()
        if native_message is None:
            native_message = message_id
            message_base = item.order_seq
            if (
                item.id != message_item_id(session_id, message_id, "message", 0)
                or message_base % MESSAGE_SLOT_WIDTH
                or message_base + MESSAGE_SLOT_WIDTH - 1 > MAX_ORDER_SEQ
            ):
                raise OpenCodeProtocolError()
        if (
            message_id != native_message
            or item.order_seq >= message_base + MESSAGE_SLOT_WIDTH
        ):
            raise OpenCodeProtocolError()
        kind = item.source["itemType"]
        expected = {
            "text": {("message", "assistant")},
            "reasoning": {("system", "assistant")},
            "tool": {("tool", "tool")},
            "message": {("message", "user"), ("system", "system")},
            "removed": {("system", "system")},
        }
        if (
            not isinstance(kind, str)
            or kind not in expected
            or (item.type, item.role) not in expected[kind]
            or (not records and kind != "message")
        ):
            raise OpenCodeProtocolError()
        invalid = False
        try:
            pair = json.loads(_text(item.source["derivedKey"], limit=4096))
        except (ValueError, RecursionError):
            invalid = True
        if invalid or not isinstance(pair, list) or len(pair) != 2 or pair[0] != kind:
            raise OpenCodeProtocolError()
        if kind == "removed":
            tombstones += 1
            if pair[1] != item.id or (item.type, item.status, item.role) != (
                "system",
                "done",
                "system",
            ):
                raise OpenCodeProtocolError()
        elif item.id != message_item_id(session_id, message_id, kind, pair[1]):
            raise OpenCodeProtocolError()
        too_large = False
        try:
            wire, size = _copy_content(_timeline_item_payload(item), limit=128 * 1024)
        except _TooLarge:
            too_large = True
        if too_large:
            raise OpenCodeProtocolError()
        flags = wire["content"].get(PROJECTION_CONTENT_KEY)
        if (
            not isinstance(flags, dict)
            or flags.get("sourceGeneration") != source.generation
            or type(flags.get("hidden")) is not bool
            or type(flags.get("partial")) is not bool
            or flags.get("version") != 1
            or type(flags.get("version")) is not int
            or flags.keys()
            != {"version", "sourceGeneration", "hidden", "partial"}
            | ({"gap"} if flags.get("partial") else set())
            | ({"livePreview"} if "livePreview" in flags else set())
            or (
                flags["partial"]
                and (not isinstance(flags.get("gap"), str) or flags["gap"] not in _GAPS)
            )
            or (prepared.representation_complete and flags["partial"])
            or (kind == "removed" and not prepared.representation_complete)
            or (kind == "removed" and (not flags["hidden"] or flags["partial"]))
            or (
                flags["hidden"]
                and (
                    kind not in ("message", "removed")
                    or (item.type, item.status, item.role)
                    != ("system", "done", "system")
                    or flags["partial"]
                    or wire["content"]
                    != {"kind": "runtime", "text": "", PROJECTION_CONTENT_KEY: flags}
                )
            )
            or wire["contentHash"]
            != timeline_content_hash(item.type, item.status, item.role, wire["content"])
        ):
            raise OpenCodeProtocolError()
        if "livePreview" in flags:
            from connector.runtimes.opencode.live_preview import preview_from_marker

            preview_from_marker(flags["livePreview"])
            if (
                kind not in {"text", "reasoning"}
                or flags["hidden"]
                or flags["partial"]
                or prepared.representation_complete
                or item.status != "running"
                or item.content.get("text") != ""
            ):
                raise OpenCodeProtocolError()
        total += size + bool(records)
        if total > MAX_PROJECTED_MESSAGE_BYTES:
            raise OpenCodeProtocolError()
        records.append(
            (
                wire,
                size,
                TimelineBatchItem(item.id, item.revision, PartLedger._digest(item)),
            )
        )
        seen.add(item.id)
        prior = item.order_seq

    if tombstones != prepared.tombstone_count:
        raise OpenCodeProtocolError()

    scope = {
        "runtime": "opencode",
        "runtimeId": runtime_id,
        "sessionId": session_id,
        "externalSessionId": native_session_id,
        "complete": False,
    }
    batches = _plan_records(records, scope)
    identity.assert_current(source)
    return batches


def _plan_records(records, scope):
    """Pure bounded encoding only; callers validate identity and item shapes."""
    notifications, chunk, budget = [], [], 2

    def finish_chunk():
        notification = {
            "method": "timeline.sync",
            "params": {**scope, "items": [row[0] for row in chunk]},
        }
        notifications.append((_encode(notification), tuple(row[2] for row in chunk)))

    for record in records:
        cost = record[1] + SERVER_ITEM_HEADROOM
        if cost + 2 > MAX_TIMELINE_BYTES:
            raise OpenCodeProtocolError()
        if chunk and (
            len(chunk) >= MAX_TIMELINE_ITEMS or budget + cost + 1 > MAX_TIMELINE_BYTES
        ):
            finish_chunk()
            chunk, budget = [], 2
        budget += cost + bool(chunk)
        chunk.append(record)
    if chunk:
        finish_chunk()

    batches, parts, units, size, plan_size = [], [], [], len(_PREFIX) + len(_SUFFIX), 0

    def finish_batch():
        nonlocal plan_size
        payload = _PREFIX + b",".join(parts) + _SUFFIX
        # Reuse the real strict envelope validation, including nesting overhead.
        invalid = False
        try:
            strict_ingest_request(json.loads(payload)["notifications"])
        except IngestReceiptProtocolError:
            invalid = True
        if invalid:
            raise OpenCodeProtocolError()
        plan_size += len(payload)
        if plan_size > MAX_PLAN_BYTES:
            raise OpenCodeProtocolError()
        batches.append(TimelineBatch(payload, tuple(units)))

    for encoded, mapping in notifications:
        if len(_PREFIX) + len(encoded) + len(_SUFFIX) > MAX_STRICT_INGEST_BYTES:
            raise OpenCodeProtocolError()
        if parts and (
            len(parts) >= MAX_STRICT_INGEST_ITEMS
            or size + len(encoded) + 1 > MAX_STRICT_INGEST_BYTES
        ):
            finish_batch()
            parts, units, size = [], [], len(_PREFIX) + len(_SUFFIX)
        size += len(encoded) + bool(parts)
        parts.append(encoded)
        units.append(mapping)
    if parts:
        finish_batch()
    return tuple(batches)
