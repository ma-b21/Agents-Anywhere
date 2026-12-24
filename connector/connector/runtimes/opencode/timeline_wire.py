"""Pure OpenCode projection -> current canonical timeline wire representation.

No publication, storage, ACKs or UI visibility is performed here. Clients must
consume opencodeProjection before this runtime can be registered by default.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, replace

from connector.runtime_protocol import RuntimeTimelineItem, timeline_content_hash
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import (
    MAX_SAFE_INTEGER,
    SourceIdentityStore,
    VerifiedSource,
)
from connector.runtimes.opencode.sessions import _text
from connector.runtimes.opencode.timeline import (
    GAP_TEXT,
    _copy_content,
    _TooLarge,
    message_item_id,
)
from connector.runtimes.opencode.timeline_index import _HEX, MAX_ORDER_SEQ

PROJECTION_CONTENT_KEY = "opencodeProjection"
_GAPS = frozenset(
    {
        "oversized_item",
        "oversized_tool_output",
        "native_tool_attachment",
        "oversized_part_count",
        "unsupported_part_type",
        "oversized_message",
        "native_attachments",
        "oversized_attachment_count",
        "unsupported_message_type",
    }
)
_STATUS = {
    "pending": "pending",
    "inProgress": "running",
    "running": "running",
    "waiting_approval": "waiting_approval",
    "done": "done",
    "failed": "failed",
    "cancelled": "cancelled",
    "interrupted": "interrupted",
    "hidden": "done",
}


def canonical_timeline_item(
    item: RuntimeTimelineItem,
    *,
    native_session_id: str,
    identity: SourceIdentityStore,
    source: VerifiedSource,
    runtime_id: str,
) -> RuntimeTimelineItem:
    """Validate a pure projection and detach only allowlisted canonical fields.

    A hidden root is an explicit same-ID update, not omission/deletion. The
    returned item still needs persisted part order/revision allocation, bounded
    strict batching and caller source/window fences. It is NOT an ACK.
    """
    session_id = identity.session_id(source, native_session_id)
    if not _text(native_session_id).startswith("ses"):
        raise OpenCodeProtocolError()
    _text(runtime_id, limit=128)
    if (
        not isinstance(item, RuntimeTimelineItem)
        or item.session_id != session_id
        or item.turn_id is not None
        or not isinstance(item.source, Mapping)
        or not isinstance(item.metadata, Mapping)
        or not isinstance(item.content, dict)
        or PROJECTION_CONTENT_KEY in item.content
        or item.source.get("runtime") != "opencode"
        or item.source.get("runtimeId") != runtime_id
        or item.source.get("sessionId") != native_session_id
        or item.metadata.get("sourceGeneration") != source.generation
        or type(item.metadata.get("projectionPartial")) is not bool
        or type(item.order_seq) is not int
        or not 0 <= item.order_seq <= MAX_ORDER_SEQ
        or type(item.revision) is not int
        or not 1 <= item.revision <= MAX_SAFE_INTEGER
        or not isinstance(item.type, str)
        or item.type not in {"message", "tool", "system"}
        or not isinstance(item.status, str)
        or item.status not in _STATUS
        or item.role not in ("user", "assistant", "system", "tool")
    ):
        raise OpenCodeProtocolError()
    native_message = _text(item.source.get("messageId"))
    kind, key = item.source.get("partKind"), item.source.get("partKey")
    if not isinstance(kind, str) or item.id != message_item_id(
        session_id, native_message, kind, key
    ):
        raise OpenCodeProtocolError()
    expected = {
        "text": {("message", "assistant")},
        "reasoning": {("system", "assistant")},
        "tool": {("tool", "tool")},
        "message": {("message", "user"), ("system", "system")},
    }
    if (item.type, item.role) not in expected[kind]:
        raise OpenCodeProtocolError()
    partial, gap = (
        item.metadata["projectionPartial"],
        item.metadata.get("projectionGap"),
    )
    if (partial and (not isinstance(gap, str) or gap not in _GAPS)) or (
        not partial and gap is not None
    ):
        raise OpenCodeProtocolError()
    hidden = item.status == "hidden"
    if hidden and (
        kind != "message"
        or item.type != "system"
        or item.role != "system"
        or partial
        or item.content != {"kind": "runtime", "text": ""}
    ):
        raise OpenCodeProtocolError()
    too_large = False
    try:
        content, _ = _copy_content(item.content)
    except _TooLarge:
        too_large = True
    if too_large:
        raise OpenCodeProtocolError()
    if partial and not content.get("text") and not content.get("output"):
        # Attachments/unknown representations must not become an empty partial
        # item even on a client that has not yet learned the structured flag.
        content["text"] = GAP_TEXT
    content[PROJECTION_CONTENT_KEY] = {
        "version": 1,
        "sourceGeneration": source.generation,
        "hidden": hidden,
        "partial": partial,
        **({"gap": gap} if partial else {}),
    }
    status = _STATUS[item.status]
    # Only the scoped AA admission log can bind an optimistic message. Do
    # not pass through a client ID supplied by a native event or projection.
    client_id = (
        identity.controls.client_id(
            source.generation, native_session_id, native_message
        )
        if item.role == "user" and item.type == kind == "message"
        else None
    )
    if client_id is not None:
        admission = identity.controls.operation(source.generation, native_session_id, native_message)
        if admission is not None and admission["kind"] == "steer":
            content["steering"] = True
    result = replace(
        item,
        status=status,
        content=content,
        content_hash=timeline_content_hash(item.type, status, item.role, content),
        source={
            "runtime": "opencode",
            "runtimeId": runtime_id,
            "sessionId": native_session_id,
            "itemId": native_message,
            "itemType": kind,
            **({"clientMessageId": client_id} if client_id is not None else {}),
            "derivedKey": json.dumps(
                [kind, key], ensure_ascii=False, separators=(",", ":")
            ),
        },
        metadata={},
    )
    try:
        _copy_content(asdict(result), limit=128 * 1024)
    except _TooLarge:
        too_large = True
    if too_large:
        raise OpenCodeProtocolError()
    identity.assert_current(source)
    return result


def canonical_hidden_item(
    item_id: str,
    *,
    native_message_id: str,
    native_session_id: str,
    identity: SourceIdentityStore,
    source: VerifiedSource,
    runtime_id: str,
    order_seq: int,
    revision: int,
) -> RuntimeTimelineItem:
    """Represent a removed part from a verified local ledger row, not omission.

    This helper validates wire shape, not the authority to hide an arbitrary ID.
    PartLedger must first resolve that saved row under the current AA/native
    message scope and a complete fenced read. No deleted native tool ID/body is
    required or reconstructed. This flag is neither deletion nor confidentiality.
    """
    session_id = identity.session_id(source, native_session_id)
    if (
        not _text(native_session_id).startswith("ses")
        or not _text(native_message_id).startswith("msg_")
        or not isinstance(item_id, str)
        or re.fullmatch(r"opencode-item-[0-9a-f]{64}", item_id) is None
        or type(order_seq) is not int
        or not 0 <= order_seq <= MAX_ORDER_SEQ
        or type(revision) is not int
        or not 1 <= revision <= MAX_SAFE_INTEGER
    ):
        raise OpenCodeProtocolError()
    _text(runtime_id, limit=128)
    content = {
        "kind": "runtime",
        "text": "",
        PROJECTION_CONTENT_KEY: {
            "version": 1,
            "sourceGeneration": source.generation,
            "hidden": True,
            "partial": False,
        },
    }
    return RuntimeTimelineItem(
        id=item_id,
        session_id=session_id,
        type="system",
        status="done",
        role="system",
        order_seq=order_seq,
        revision=revision,
        content=content,
        content_hash=timeline_content_hash("system", "done", "system", content),
        source={
            "runtime": "opencode",
            "runtimeId": runtime_id,
            "sessionId": native_session_id,
            "itemId": native_message_id,
            "itemType": "removed",
            "derivedKey": json.dumps(["removed", item_id], separators=(",", ":")),
        },
    )


def canonical_missing_item(
    item_id: str,
    *,
    native_message_hash: str,
    native_session_id: str,
    identity: SourceIdentityStore,
    source: VerifiedSource,
    runtime_id: str,
    order_seq: int,
    revision: int,
) -> RuntimeTimelineItem:
    """Shape only, NOT authority to hide a supplied AA item ID.

    MissingMessageLedger must first resolve the absent hash and saved part row.
    No requestable message ID is known, reconstructed or invented here. Native
    reread/window fences and strict receipt handling remain caller obligations.
    """
    session_id = identity.session_id(source, native_session_id)
    if (
        not _text(native_session_id).startswith("ses")
        or not isinstance(native_message_hash, str)
        or not _HEX.fullmatch(native_message_hash)
        or not isinstance(item_id, str)
        or re.fullmatch(r"opencode-item-[0-9a-f]{64}", item_id) is None
        or type(order_seq) is not int
        or not 0 <= order_seq <= MAX_ORDER_SEQ
        or type(revision) is not int
        or not 1 <= revision <= MAX_SAFE_INTEGER
    ):
        raise OpenCodeProtocolError()
    _text(runtime_id, limit=128)
    content = {
        "kind": "runtime",
        "text": "",
        PROJECTION_CONTENT_KEY: {
            "version": 1,
            "sourceGeneration": source.generation,
            "hidden": True,
            "partial": False,
        },
    }
    return RuntimeTimelineItem(
        id=item_id,
        session_id=session_id,
        type="system",
        status="done",
        role="system",
        order_seq=order_seq,
        revision=revision,
        content=content,
        content_hash=timeline_content_hash("system", "done", "system", content),
        source={
            "runtime": "opencode",
            "runtimeId": runtime_id,
            "sessionId": native_session_id,
            "itemType": "removedMessage",
            "derivedKey": json.dumps(
                ["removedMessage", native_message_hash, item_id], separators=(",", ":")
            ),
        },
    )
