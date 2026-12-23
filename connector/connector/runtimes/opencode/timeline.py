"""Bounded native message projection, shared identities for history/live adapters."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from typing import Any

from connector.runtime_protocol import RuntimeTimelineItem, timeline_content_hash
from connector.runtimes.opencode.attachments import linked_files
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import (
    MAX_SAFE_INTEGER,
    SourceIdentityStore,
    VerifiedSource,
)
from connector.runtimes.opencode.sessions import _text, _timestamp

MAX_MESSAGE_PARTS = 1024
MAX_ITEM_CONTENT_BYTES = 96 * 1024
MAX_PROJECTED_MESSAGE_BYTES = 2 * 1024 * 1024
MAX_ATTACHMENT_DESCRIPTORS = 128
GAP_TEXT = (
    "Content is too large or unavailable here; view it in the native OpenCode client."
)


class _TooLarge(Exception):
    pass


def _copy_content(
    value: dict[str, Any], *, limit: int = MAX_ITEM_CONTENT_BYTES
) -> tuple[dict[str, Any], int]:
    """Detach JSON without retaining arbitrary native mappings or large output."""
    encoded = bytearray()
    nodes = 0

    def visit(node, depth):
        nonlocal nodes
        nodes += 1
        if depth > 128:
            raise OpenCodeProtocolError()
        if nodes > 65536:
            raise _TooLarge()
        if isinstance(node, dict):
            for key, child in node.items():
                if not isinstance(key, str):
                    raise OpenCodeProtocolError()
                visit(child, depth + 1)
        elif isinstance(node, list):
            for child in node:
                visit(child, depth + 1)
        elif node is not None and type(node) not in (str, int, float, bool):
            raise OpenCodeProtocolError()

    visit(value, 0)
    failed = False
    try:
        for chunk in json.JSONEncoder(
            ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).iterencode(value):
            # Check characters before encoding a huge single string chunk.
            if len(chunk) > limit:
                raise _TooLarge()
            raw = chunk.encode("utf-8")
            if len(encoded) + len(raw) > limit:
                raise _TooLarge()
            encoded.extend(raw)
        copied = json.loads(encoded)
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        failed = True
    if failed:
        raise OpenCodeProtocolError()
    return copied, len(encoded)


def _body_text(value: Any) -> str:
    if not isinstance(value, str):
        raise OpenCodeProtocolError()
    # UTF-8 and byte budget are checked by the detached content encoder. Unlike
    # IDs, message bodies may contain tabs/newlines and other JSON text content.
    return value


def message_item_id(session_id: str, message_id: str, kind: str, key: str | int) -> str:
    """No text deduplication, inferred execution identity or global part index."""
    _text(session_id)
    if not _text(message_id).startswith("msg_"):
        raise OpenCodeProtocolError()
    if kind in ("text", "reasoning"):
        if type(key) is not int or not 0 <= key <= MAX_SAFE_INTEGER:
            raise OpenCodeProtocolError()
    elif kind == "tool":
        _text(key)
    elif kind != "message" or type(key) is not int or key != 0:
        raise OpenCodeProtocolError()
    encoded = json.dumps(
        [session_id, message_id, kind, key], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return "opencode-item-" + hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class MessageProjection:
    items: tuple[RuntimeTimelineItem, ...]
    complete: bool
    next_order_seq: int


class _Projection:
    def __init__(
        self,
        session_id: str,
        native_session_id: str,
        message_id: str,
        runtime_id: str,
        generation: str,
        first_order_seq: int,
        revision: int,
    ):
        self.session_id = session_id
        self.native_session_id = native_session_id
        self.message_id = message_id
        self.runtime_id = runtime_id
        self.generation = generation
        self.order_seq = first_order_seq
        self.revision = revision
        self.items: list[RuntimeTimelineItem] = []
        self.complete = True
        self.bytes = 0

    def emit(
        self,
        kind: str,
        key: str | int,
        item_type: str,
        status: str,
        role: str,
        content: dict[str, Any],
        *,
        gap: str | None = None,
    ) -> None:
        oversized = False
        try:
            content, size = _copy_content(content)
        except _TooLarge:
            oversized = True
        if oversized:
            gap = "oversized_item"
            content, size = _copy_content(
                {
                    "kind": "tool_call"
                    if item_type == "tool"
                    else "markdown"
                    if item_type == "message"
                    else "notice",
                    "text": GAP_TEXT,
                    "output": GAP_TEXT,
                }
            )
        # Reserve room for a final explicit gap marker; never silently truncate
        # a message into a supposedly complete representation.
        item = RuntimeTimelineItem(
            id=message_item_id(self.session_id, self.message_id, kind, key),
            session_id=self.session_id,
            type=item_type,
            status=status,
            order_seq=self.order_seq,
            revision=self.revision,
            content_hash=timeline_content_hash(item_type, status, role, content),
            role=role,
            turn_id=None,
            content=content,
            source={
                "runtime": "opencode",
                "runtimeId": self.runtime_id,
                "sessionId": self.native_session_id,
                "messageId": self.message_id,
                "partKind": kind,
                "partKey": key,
            },
            metadata={
                "sourceGeneration": self.generation,
                "projectionPartial": gap is not None,
                **({"projectionGap": gap} if gap else {}),
            },
        )
        _, size = _copy_content(asdict(item), limit=128 * 1024)
        if self.bytes + size + 2048 > MAX_PROJECTED_MESSAGE_BYTES:
            raise _TooLarge()
        self.complete = self.complete and gap is None
        self.items.append(item)
        self.order_seq += 1
        self.bytes += size

    def gap(self, reason: str) -> None:
        # A message-level gap has a stable identity shared with its normal root.
        # The caller must reconcile that root (including hiding stale gaps).
        content = {"kind": "notice", "text": GAP_TEXT}
        root_id = message_item_id(self.session_id, self.message_id, "message", 0)
        for index, item in enumerate(self.items):
            if item.id == root_id:
                self.items[index] = replace(
                    item,
                    type="system",
                    status="done",
                    role="system",
                    content=content,
                    content_hash=timeline_content_hash(
                        "system", "done", "system", content
                    ),
                    metadata={
                        **item.metadata,
                        "projectionPartial": True,
                        "projectionGap": reason,
                    },
                )
                _, before = _copy_content(asdict(item), limit=128 * 1024)
                _, after = _copy_content(asdict(self.items[index]), limit=128 * 1024)
                self.bytes += after - before
                self.complete = False
                return
        self.emit("message", 0, "system", "done", "system", content, gap=reason)


def _tool_content(part: dict[str, Any]) -> tuple[dict[str, Any], str, str | None]:
    name = _text(part.get("name"))
    time = part.get("time")
    state = part.get("state")
    if not isinstance(time, dict) or not isinstance(state, dict):
        raise OpenCodeProtocolError()
    _timestamp(time.get("created"))
    for field in ("ran", "completed"):
        if field in time:
            _timestamp(time[field])
    status = state.get("status")
    if status not in ("streaming", "running", "completed", "error"):
        raise OpenCodeProtocolError()
    native_input = state.get("input")
    if not isinstance(native_input, str if status == "streaming" else dict):
        raise OpenCodeProtocolError()
    content = {"kind": "tool_call", "title": name, "input": native_input}
    gap = None
    outputs = state.get("content", [])
    if not isinstance(outputs, list):
        raise OpenCodeProtocolError()
    if status == "completed" and not outputs:
        raise OpenCodeProtocolError()
    if len(outputs) > MAX_MESSAGE_PARTS:
        return (
            {"kind": "tool_call", "title": name, "output": GAP_TEXT},
            "done"
            if status == "completed"
            else "failed"
            if status == "error"
            else "running",
            "oversized_tool_output",
        )
    text = []
    text_size = 0
    for output in outputs:
        if not isinstance(output, dict):
            raise OpenCodeProtocolError()
        if output.get("type") == "text":
            output_text = _body_text(output.get("text"))
            text_size += len(output_text) + 1
            if text_size > MAX_ITEM_CONTENT_BYTES:
                text = [GAP_TEXT]
                gap = "oversized_tool_output"
                break
            text.append(output_text)
        else:
            # Do not export file URI/data or follow native URLs. P4 owns actual
            # authorized attachment transfer; arbitrary output stays native.
            text.append("[Non-text tool output is available in the native client.]")
            gap = "native_tool_attachment"
    if status == "error":
        if not isinstance(state.get("error"), dict):
            raise OpenCodeProtocolError()
        text.append("OpenCode tool failed; details are available in the native client.")
    if text:
        content["output"] = "\n".join(text)
    return (
        content,
        {
            "streaming": "inProgress",
            "running": "running",
            "completed": "done",
            "error": "failed",
        }[status],
        gap,
    )


def project_native_message(
    value: Any,
    *,
    native_session_id: str,
    identity: SourceIdentityStore,
    source: VerifiedSource,
    runtime_id: str,
    first_order_seq: int,
    revision: int,
) -> MessageProjection:
    """Project a single message; the caller owns persisted order/revision/ACKs.

    `complete` describes representation, NOT pagination, execution completion,
    stable calibration or permission to delete older timeline items.
    """
    session_id = identity.session_id(source, native_session_id)
    if not _text(native_session_id).startswith("ses"):
        raise OpenCodeProtocolError()
    _text(runtime_id)
    if not isinstance(value, dict) or not isinstance(value.get("time"), dict):
        raise OpenCodeProtocolError()
    message_id = _text(value.get("id"))
    if not message_id.startswith("msg_"):
        raise OpenCodeProtocolError()
    _timestamp(value["time"].get("created"))
    for field in ("streamed", "completed"):
        if field in value["time"]:
            _timestamp(value["time"][field])
    native_type = _text(value.get("type"), limit=128)
    if (
        type(first_order_seq) is not int
        or not 0 <= first_order_seq <= MAX_SAFE_INTEGER - MAX_MESSAGE_PARTS - 2
        or type(revision) is not int
        or not 1 <= revision <= MAX_SAFE_INTEGER
    ):
        raise OpenCodeProtocolError()
    projection = _Projection(
        session_id,
        native_session_id,
        message_id,
        runtime_id,
        source.generation,
        first_order_seq,
        revision,
    )
    client_id = (
        identity.controls.client_id(source.generation, native_session_id, message_id)
        if native_type == "user"
        else None
    )
    if native_type == "assistant":
        parts = value.get("content")
        if not isinstance(parts, list):
            raise OpenCodeProtocolError()
        if len(parts) > MAX_MESSAGE_PARTS:
            projection.gap("oversized_part_count")
        else:
            # Always reconcile the root, so retrying a step can hide an older
            # error/gap rather than leaving a permanent failure card.
            has_error = "error" in value
            if has_error and not isinstance(value["error"], dict):
                raise OpenCodeProtocolError()
            projection.emit(
                "message",
                0,
                "system",
                "failed" if has_error else "hidden",
                "system",
                {
                    "kind": "error" if has_error else "runtime",
                    "text": "OpenCode step failed; details are available in the native client."
                    if has_error
                    else "",
                },
            )
            ordinals = {"text": 0, "reasoning": 0}
            tool_ids = set()
            for part in parts:
                if not isinstance(part, dict):
                    raise OpenCodeProtocolError()
                part_type = part.get("type")
                exhausted = False
                try:
                    if part_type in ("text", "reasoning"):
                        ordinal = ordinals[part_type]
                        ordinals[part_type] += 1
                        status = (
                            "failed"
                            if has_error
                            else "done"
                            if "streamed" in value["time"]
                            or "completed" in value["time"]
                            else "inProgress"
                        )
                        if part_type == "reasoning" and "time" in part:
                            if not isinstance(part["time"], dict):
                                raise OpenCodeProtocolError()
                            _timestamp(part["time"].get("created"))
                            if "completed" in part["time"]:
                                _timestamp(part["time"]["completed"])
                                if not has_error:
                                    status = "done"
                        projection.emit(
                            part_type,
                            ordinal,
                            "message" if part_type == "text" else "system",
                            status,
                            "assistant",
                            {
                                "kind": "markdown"
                                if part_type == "text"
                                else "reasoning",
                                "text": _body_text(part.get("text")),
                            },
                        )
                    elif part_type == "tool":
                        tool_id = _text(part.get("id"))
                        if tool_id in tool_ids:
                            # Publisher normally prevents this, but the REST
                            # schema/legacy rewritten history does not.
                            raise OpenCodeProtocolError()
                        tool_ids.add(tool_id)
                        content, status, gap = _tool_content(part)
                        projection.emit(
                            "tool", tool_id, "tool", status, "tool", content, gap=gap
                        )
                    else:
                        projection.gap("unsupported_part_type")
                        break
                except _TooLarge:
                    exhausted = True
                if exhausted:
                    projection.gap("oversized_message")
                    break
    elif native_type in ("user", "system", "synthetic", "skill"):
        content = {
            "kind": "markdown" if native_type == "user" else "system",
            "text": _body_text(value.get("text")),
        }
        gap = None
        if native_type == "user":
            files = value.get("files", [])
            if not isinstance(files, list):
                raise OpenCodeProtocolError()
            if files or value.get("agents") or value.get("skills"):
                gap = "native_attachments"
            if len(files) > MAX_ATTACHMENT_DESCRIPTORS:
                gap = "oversized_attachment_count"
                if not content["text"]:
                    content["text"] = GAP_TEXT
            elif files:
                content["attachments"] = [
                    {
                        "name": _text(file.get("name", "Attachment"), limit=4096),
                        "mediaType": _text(file.get("mime"), limit=512),
                        "unavailable": True,
                    }
                    for file in files
                    if isinstance(file, dict)
                ]
                if len(content["attachments"]) != len(files):
                    raise OpenCodeProtocolError()
                if client_id is not None:
                    refs = linked_files(
                        identity.controls,
                        source.generation,
                        native_session_id,
                        message_id,
                        files,
                    )
                    if refs is not None:
                        content["attachments"] = refs
                        if not value.get("agents") and not value.get("skills"):
                            gap = None
        projection.emit(
            "message",
            0,
            "message" if native_type == "user" else "system",
            "done",
            "user" if native_type == "user" else "system",
            content,
            gap=gap,
        )
    elif native_type == "idle":
        outcome = value.get("outcome")
        if outcome not in ("succeeded", "failed", "interrupted"):
            raise OpenCodeProtocolError()
        # A historical idle marker never mutates current session/turn state.
        projection.emit(
            "message",
            0,
            "system",
            "done",
            "system",
            {"kind": "runtime", "text": "OpenCode execution " + outcome},
        )
    elif native_type == "compaction":
        status = value.get("status")
        if status not in ("running", "completed", "failed"):
            raise OpenCodeProtocolError()
        projection.emit(
            "message",
            0,
            "system",
            {"running": "running", "completed": "done", "failed": "failed"}[status],
            "system",
            {
                "kind": "compact",
                "text": "OpenCode compaction failed; details are available in the native client."
                if status == "failed"
                else _body_text(value.get("summary")),
            },
        )
    elif native_type in ("agent-switched", "model-switched", "location-switched"):
        projection.emit(
            "message",
            0,
            "system",
            "done",
            "system",
            {"kind": "runtime", "text": "OpenCode " + native_type},
        )
    else:
        projection.gap("unsupported_message_type")
    if client_id is not None and native_type == "user":
        projection.items = [
            replace(item, source={**item.source, "clientMessageId": client_id})
            for item in projection.items
        ]
    return MessageProjection(
        tuple(projection.items), projection.complete, projection.order_seq
    )
