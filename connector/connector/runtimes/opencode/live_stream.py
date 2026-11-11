"""One bounded SSE candidate consumer; only existing REST-confirmed slots publish.

No native reads, task creation, history cache or text-as-canonical shortcut.
The runtime's single recovery loop owns flushing and the shared publisher lock.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field, replace

from connector.runtimes.opencode.live_candidates import LiveCandidateStore
from connector.runtimes.opencode.live_preview import LivePreview
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.runtimes.opencode.timeline import (
    MessageProjection,
    _copy_content,
    _TooLarge,
)


@dataclass
class _Live:
    handle: object
    preview_id: str = field(default_factory=lambda: secrets.token_hex(16))
    seen: set = field(default_factory=set, repr=False)
    baseline: object = field(default=None, repr=False)
    ticket: object = None
    sent_version: int = -1


class LiveStream:
    def __init__(self):
        self.store = LiveCandidateStore()
        self.entries = {}

    def reset(self, native=None):
        if native is None:
            self.store.reset()
            self.entries.clear()
        else:
            entry = self.entries.pop(native, None)
            if entry is not None:
                self.store.release(entry.handle)

    def consume(self, event):
        """Only starts witnessed on this physical stream admit a fresh prefix."""
        data = event.get("data")
        native = data.get("sessionID") if isinstance(data, dict) else None
        if not isinstance(native, str):
            self.reset()
            return
        kind = event["type"]
        if kind == "session.step.started":
            self.reset(native)
            if len(self.entries) >= 4:
                return
            handle = self.store.start_step(native, data.get("assistantMessageID"))
            if handle is not None:
                self.entries[native] = _Live(handle)
            return
        entry = self.entries.get(native)
        if entry is None:
            return
        if data.get("assistantMessageID") != entry.handle.message_id:
            self.reset(native)
            return
        event_id = event.get("id")
        if (
            not isinstance(event_id, str)
            or len(event_id) > 128
            or event_id in entry.seen
            or len(entry.seen) >= 8192
        ):
            self.reset(native)
            return
        entry.seen.add(event_id)
        for part_kind in ("text", "reasoning"):
            prefix = "session." + part_kind + "."
            if kind == prefix + "started":
                if not self.store.start_part(
                    entry.handle, part_kind, data.get("ordinal")
                ):
                    self.reset(native)
                return
            if kind == prefix + "delta":
                if not self.store.append_delta(
                    entry.handle, part_kind, data.get("ordinal"), data.get("delta")
                ):
                    self.reset(native)
                return
            if kind == prefix + "ended":
                if not self.store.end_part(
                    entry.handle, part_kind, data.get("ordinal"), data.get("text")
                ):
                    self.reset(native)
                return
        # Any unrecognized durable rewrite/terminal event drops the live prefix.
        # Tool-only ephemeral events neither supply text nor change this cache.
        if kind not in {"session.tool.input.delta", "session.tool.progress"}:
            self.reset(native)

    def observed(self, native, message, projection, prepared, ticket):
        entry = self.entries.get(native)
        if entry is None or entry.handle.message_id != message:
            return
        # Retain only this active step, not every message seen during history.
        # Native item content is detached by the projector; freeze our copy too.
        try:
            _copy_content(
                {"items": [dict(i.content) for i in projection.items]}, limit=256 * 1024
            )
        except _TooLarge:
            self.reset(native)
            return
        orders = {item.id: item.order_seq for item in prepared.items}
        entry.baseline = MessageProjection(
            tuple(
                replace(item, order_seq=orders[item.id]) for item in projection.items
            ),
            False,
            projection.next_order_seq,
        )
        entry.ticket = ticket
        entry.preview_id = secrets.token_hex(16)  # REST clears retire the old lifecycle
        entry.sent_version = -1

    def pending(self, native):
        entry = self.entries.get(native)
        if entry is None or entry.baseline is None:
            return None
        snapshot = self.store.snapshot(entry.handle)
        if snapshot is None or snapshot.version == entry.sent_version:
            return None
        parts = {
            (p.kind, p.ordinal): p for p in snapshot.parts if not p.ended and p.text
        }
        previews = {}
        selected = []
        for item in entry.baseline.items:
            kind, key = item.source["partKind"], item.source["partKey"]
            if kind == "message":
                selected.append(item)
            elif (
                (kind, key) in parts
                and item.status == "inProgress"
                and item.content.get("text") == ""
            ):
                # A mid-stream attach or rewritten/nonempty REST prefix is NOT
                # proof that our witnessed deltas start at that body's origin.
                selected.append(item)
                part = parts[kind, key]
                previews[item.id] = LivePreview(
                    entry.preview_id, part.version, part.text
                )
        if not previews:
            entry.sent_version = snapshot.version
            return None
        return (
            entry,
            snapshot.version,
            replace(entry.baseline, items=tuple(selected)),
            previews,
        )

    async def flush(self, sync):
        for native in tuple(self.entries):
            pending = self.pending(native)
            if pending is None or native in sync._inflight:
                continue
            entry, version, projection, previews = pending
            owner_entry = sync._pool._entries.get(native)
            if owner_entry is None or owner_entry.task is not None:
                continue
            owner = owner_entry.owner
            attempt = owner._attempt
            if (
                attempt is None
                or attempt.ticket is not entry.ticket
                or owner._proof is None
            ):
                continue

            def guard(native=native, entry=entry, owner=owner, attempt=attempt):
                sync._check()
                if self.entries.get(native) is not entry:
                    raise OpenCodeCalibrationChanged()
                owner._check_attempt(attempt, sealed=True)

            try:
                guard()
                result = await owner._history._publisher.publish_live_preview(
                    native,
                    entry.handle.message_id,
                    projection,
                    previews,
                    ticket=owner._proof,
                    guard=guard,
                )
                guard()
                if result.fully_accepted:
                    entry.sent_version = version  # never ACK a newer in-flight suffix
            except OpenCodeCalibrationChanged:
                sync._check()  # true source/scope failures still quarantine
                if self.entries.get(native) is entry:
                    self.reset(native)
                sync.request(native)  # a normal durable/ACK race is local recovery

    def ready(self, sync):
        for native, entry in self.entries.items():
            owner_entry = sync._pool._entries.get(native)
            if (
                native not in sync._inflight
                and owner_entry is not None
                and owner_entry.task is None
                and owner_entry.owner._proof is not None
                and owner_entry.owner._attempt is not None
                and owner_entry.owner._attempt.ticket is entry.ticket
                and self.store.version(entry.handle) not in (None, entry.sent_version)
            ):
                return True
        return False
