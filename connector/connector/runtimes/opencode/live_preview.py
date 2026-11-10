"""Pure canonical-only provisional marker codec; NOT a publisher or freshness proof.

Markers are durable content if ever published. No caller currently publishes
them; all clients' live-only activation/expiry gates must land before wiring.
This module owns no cache, timer, subscription, ledger, source or ACK authority.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields, replace

from connector.runtime_protocol import RuntimeTimelineItem, timeline_content_hash
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import MAX_SAFE_INTEGER, _generation
from connector.runtimes.opencode.sessions import _text
from connector.runtimes.opencode.timeline import (
    _copy_content,
    _TooLarge,
    message_item_id,
)
from connector.runtimes.opencode.timeline_index import MAX_ORDER_SEQ
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY

LIVE_PREVIEW_KEY = "livePreview"
MAX_PREVIEW_TEXT_BYTES = 64 * 1024
MAX_PREVIEW_ITEM_BYTES = 128 * 1024
_MARKER_FIELDS = {"version", "provisional", "previewId", "keyVersion", "text"}
_SOURCE_FIELDS = {
    "runtime",
    "runtimeId",
    "sessionId",
    "itemId",
    "itemType",
    "derivedKey",
}


def _validate_preview(preview_id, key_version, text):
    if (
        type(preview_id) is not str
        or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", preview_id) is None
        or type(key_version) is not int
        or not 1 <= key_version <= MAX_SAFE_INTEGER
        or type(text) is not str
        or len(text) > MAX_PREVIEW_TEXT_BYTES
    ):
        raise OpenCodeProtocolError()
    valid = False
    try:
        valid = len(text.encode("utf-8")) <= MAX_PREVIEW_TEXT_BYTES
    except UnicodeError:
        pass
    if not valid:
        raise OpenCodeProtocolError()


@dataclass(frozen=True, slots=True)
class LivePreview:
    """A bounded full prefix, never canonical text or permission to publish."""

    preview_id: str
    key_version: int
    text: str = field(repr=False)

    def __post_init__(self):
        _validate_preview(self.preview_id, self.key_version, self.text)


def preview_from_marker(value: object) -> LivePreview:
    """Strict schema decode without retaining the caller's dict or error body."""
    if (
        type(value) is not dict
        or value.keys() != _MARKER_FIELDS
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["provisional"] is not True
    ):
        raise OpenCodeProtocolError()
    return LivePreview(value["previewId"], value["keyVersion"], value["text"])


def preview_to_marker(preview: LivePreview) -> dict:
    if type(preview) is not LivePreview:
        raise OpenCodeProtocolError()
    # Revalidate even a frozen value: it is not an unforgeable capability.
    _validate_preview(preview.preview_id, preview.key_version, preview.text)
    return {
        "version": 1,
        "provisional": True,
        "previewId": preview.preview_id,
        "keyVersion": preview.key_version,
        "text": preview.text,
    }


def _item_value(item):
    return {f.name: getattr(item, f.name) for f in fields(RuntimeTimelineItem)}


def _canonical_copy(item):
    """Check/detach canonical text/reasoning shape, NOT its source provenance."""
    if type(item) is not RuntimeTimelineItem:
        raise OpenCodeProtocolError()
    oversized = False
    try:
        value, _ = _copy_content(_item_value(item), limit=MAX_PREVIEW_ITEM_BYTES)
        _copy_content(value["content"])
    except _TooLarge:
        oversized = True
    if oversized:
        raise OpenCodeProtocolError()
    result = RuntimeTimelineItem(**value)
    source, content = result.source, result.content
    if (
        type(source) is not dict
        or source.keys() != _SOURCE_FIELDS
        or source.get("runtime") != "opencode"
        or source.get("itemType") not in ("text", "reasoning")
        or type(content) is not dict
        or type(content.get("text")) is not str
        or result.metadata != {}
        or result.turn_id is not None
        or result.role != "assistant"
        or type(result.order_seq) is not int
        or not 0 <= result.order_seq <= MAX_ORDER_SEQ
        or type(result.revision) is not int
        or not 1 <= result.revision <= MAX_SAFE_INTEGER
        or result.status not in ("running", "done", "failed")
    ):
        raise OpenCodeProtocolError()
    kind = source["itemType"]
    if (result.type, content.get("kind")) != (
        ("message", "markdown") if kind == "text" else ("system", "reasoning")
    ):
        raise OpenCodeProtocolError()
    _text(source.get("runtimeId"), limit=128)
    native_session = _text(source.get("sessionId"))
    native_message = _text(source.get("itemId"))
    _text(source.get("derivedKey"), limit=128)
    if (
        not native_session.startswith("ses")
        or type(result.session_id) is not str
        or re.fullmatch(r"opencode-[0-9a-f]{64}", result.session_id) is None
    ):
        raise OpenCodeProtocolError()
    # derivedKey is the exact canonical [kind, ordinal] JSON form, not an ID or
    # execution-order claim. Parse it only after bounding the string above.
    key = None
    try:
        key = json.loads(source["derivedKey"])
    except ValueError:
        pass
    if (
        type(key) is not list
        or len(key) != 2
        or key[0] != kind
        or type(key[1]) is not int
        or not 0 <= key[1] <= MAX_SAFE_INTEGER
        or source["derivedKey"] != json.dumps(key, separators=(",", ":"))
        or result.id != message_item_id(result.session_id, native_message, kind, key[1])
    ):
        raise OpenCodeProtocolError()
    flags = content.get(PROJECTION_CONTENT_KEY)
    if (
        type(flags) is not dict
        or flags.keys() - {LIVE_PREVIEW_KEY}
        != {"version", "sourceGeneration", "hidden", "partial"}
        or type(flags.get("version")) is not int
        or flags["version"] != 1
        or not _generation(flags.get("sourceGeneration"))
        or flags.get("hidden") is not False
        or flags.get("partial") is not False
    ):
        raise OpenCodeProtocolError()
    if LIVE_PREVIEW_KEY in flags:
        preview_from_marker(flags[LIVE_PREVIEW_KEY])
    if result.content_hash != timeline_content_hash(
        result.type, result.status, result.role, content
    ):
        raise OpenCodeProtocolError()
    return result


def _rehash(item):
    return replace(
        item,
        content_hash=timeline_content_hash(
            item.type, item.status, item.role, item.content
        ),
    )


def strip_live_preview(item: RuntimeTimelineItem) -> RuntimeTimelineItem:
    """Return a detached baseline; no cache, ACK, TTL or generation is changed."""
    result = _canonical_copy(item)
    result.content[PROJECTION_CONTENT_KEY].pop(LIVE_PREVIEW_KEY, None)
    return _rehash(result)


def attach_live_preview(
    item: RuntimeTimelineItem, preview: LivePreview
) -> RuntimeTimelineItem:
    """Replace only the marker/hash, or return a detached unmarked full baseline.

    Combined JSON content/item overflow degrades to baseline, never a truncated
    suffix/prefix. Malformed input is refused, not silently repaired. A caller
    must separately constrain total message/batch bytes and publication rights.
    """
    marker = preview_to_marker(preview)
    baseline = strip_live_preview(item)
    # Keep the detached fallback intact; do not mutate the caller or old marker.
    content, _ = _copy_content(baseline.content)
    content[PROJECTION_CONTENT_KEY][LIVE_PREVIEW_KEY] = marker
    result = replace(baseline, content=content)
    oversized = False
    try:
        _copy_content(content)
        result = _rehash(result)
        _copy_content(_item_value(result), limit=MAX_PREVIEW_ITEM_BYTES)
    except _TooLarge:
        oversized = True
    return baseline if oversized else result
