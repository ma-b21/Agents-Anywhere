"""Single-event-loop, live-only calibration window with bounded ownership."""

from __future__ import annotations

import json
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from connector.runtimes.opencode.errors import (
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.event_lanes import ephemeral_session
from connector.runtimes.opencode.events import MAX_EVENT_BYTES, decode_json
from connector.runtimes.opencode.sessions import _text


@dataclass(frozen=True, slots=True)
class WindowLimits:
    max_events: int = 2048
    max_bytes: int = 16 * 1024 * 1024
    max_event_bytes: int = MAX_EVENT_BYTES
    max_dirty_sessions: int = 1024
    max_tickets: int = 32

    def __post_init__(self) -> None:
        for value, ceiling in (
            (self.max_events, 2048),
            (self.max_bytes, 16 * 1024 * 1024),
            (self.max_event_bytes, MAX_EVENT_BYTES),
            (self.max_dirty_sessions, 1024),
            (self.max_tickets, 32),
        ):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError("Invalid OpenCode event window budget")


@dataclass(frozen=True, slots=True)
class BufferedEvent:
    session_id: str | None
    payload: bytes = field(repr=False)
    ephemeral: bool = False

    def decode(self) -> dict[str, Any]:
        # Payload was validated/detached at admission; callers receive a new map.
        value = decode_json(self.payload)
        if not isinstance(value, dict):
            raise OpenCodeProtocolError()
        return value


@dataclass(frozen=True, slots=True)
class WindowTicket:
    epoch: int
    serial: int
    session_id: str | None


@dataclass(frozen=True, slots=True)
class SessionCleanProof:
    """A bounded, original-object capability, not reconstructible clean state."""

    epoch: int
    serial: int
    session_id: str


def _encode_event(event: Any, limit: int) -> tuple[bytes, dict[str, Any]] | None:
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("type"), str)
        or not event["type"]
        or "data" not in event
    ):
        raise OpenCodeProtocolError()
    encoded = bytearray()
    failed = False
    try:
        for chunk in json.JSONEncoder(
            ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).iterencode(event):
            if len(chunk) > limit:
                return None
            raw = chunk.encode("utf-8")
            if len(encoded) + len(raw) > limit:
                return None
            encoded.extend(raw)
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        failed = True
    if failed:
        raise OpenCodeProtocolError()
    payload = bytes(encoded)
    # Share the one detached, strict decode with classification. Do not parse
    # each potentially large streaming frame a second time for its lane.
    decoded = decode_json(payload)
    if not isinstance(decoded, dict):
        raise OpenCodeProtocolError()
    return payload, decoded


def _session_id(value: Any) -> str:
    if not _text(value).startswith("ses"):
        raise OpenCodeProtocolError()
    return value


class LiveEventWindow:
    """Concurrency fences, not publication receipts or a persistent event log.

    Tickets are valid only by object identity while registered in this window.
    No per-clean-session version/tombstone table grows with historical sessions.
    The owning runtime must separately fence its persistent source generation.
    """

    def __init__(self, limits: WindowLimits | None = None):
        self.limits = limits or WindowLimits()
        self.connected = False
        self.runtime_dirty = True
        self.epoch = 0
        self._serial = 0
        self._queue: deque[BufferedEvent] = deque()
        self._bytes = 0
        self._dirty: OrderedDict[str, None] = OrderedDict()
        self._tickets: OrderedDict[str, WindowTicket] = OrderedDict()
        self._clean: OrderedDict[str, SessionCleanProof] = OrderedDict()
        self._inventory_ticket: WindowTicket | None = None

    @property
    def buffered_events(self) -> int:
        return len(self._queue)

    @property
    def buffered_bytes(self) -> int:
        return self._bytes

    @property
    def dirty_sessions(self) -> tuple[str, ...]:
        return tuple(self._dirty)

    @property
    def ticket_count(self) -> int:
        return len(self._tickets)

    @property
    def clean_proof_count(self) -> int:
        return len(self._clean)

    def open(self) -> None:
        """Called after the actual subscription is established, not before GET."""
        self._reset(connected=True)

    def close(self) -> None:
        self._reset(connected=False)

    def require_runtime_reconcile(self) -> None:
        """Server reconnect/source reset/explicit refresh invalidates old work."""
        self._reset(connected=self.connected)

    def _reset(self, *, connected: bool) -> None:
        self.epoch += 1
        self.connected = connected
        self.runtime_dirty = True
        self._queue.clear()
        self._bytes = 0
        self._dirty.clear()
        self._tickets.clear()
        self._clean.clear()
        self._inventory_ticket = None

    def _require_connected(self) -> None:
        if not self.connected:
            raise OpenCodeTransportError("closed")

    def _mark_dirty(self, native_id: str) -> None:
        if (
            native_id not in self._dirty
            and len(self._dirty) >= self.limits.max_dirty_sessions
        ):
            self.require_runtime_reconcile()
        self._dirty.setdefault(native_id, None)

    def append(self, event: dict[str, Any], *, session_id: str | None) -> bool:
        """Compatibility boolean admission; classification cannot be caller supplied."""
        return self.admit(event, session_id=session_id) is not None

    def admit(
        self, event: dict[str, Any], *, session_id: str | None
    ) -> BufferedEvent | None:
        """Return the detached admission. Overflow requires a full native rebase.

        The caller extracts a verified session hint; None is a global/unknown
        change. Connection/heartbeat control frames must be handled separately.
        Only strictly verified ephemeral events preserve calibrated REST proofs.
        """
        self._require_connected()
        try:
            if session_id is not None:
                _session_id(session_id)
            encoded = _encode_event(event, self.limits.max_event_bytes)
        except OpenCodeProtocolError:
            self.require_runtime_reconcile()
            raise
        if encoded is None:
            self.require_runtime_reconcile()
            return None
        payload, decoded = encoded
        if (
            len(self._queue) >= self.limits.max_events
            or self._bytes + len(payload) > self.limits.max_bytes
        ):
            self.require_runtime_reconcile()
            return None
        native = ephemeral_session(decoded)
        ephemeral = native is not None and native == session_id
        if native is not None and native != session_id:
            # A hint cannot turn a valid event for A into a no-op/change for B.
            session_id = None
        if ephemeral:
            admitted = BufferedEvent(session_id, payload, ephemeral=True)
            self._queue.append(admitted)
            self._bytes += len(payload)
            return admitted
        self._inventory_ticket = None
        if session_id is None:
            self.require_runtime_reconcile()
        else:
            self._tickets.pop(session_id, None)
            self._clean.pop(session_id, None)
            self._mark_dirty(session_id)
        admitted = BufferedEvent(session_id, payload)
        self._queue.append(admitted)
        self._bytes += len(payload)
        return admitted

    def pop(self) -> BufferedEvent | None:
        if not self._queue:
            return None
        event = self._queue.popleft()
        self._bytes -= len(event.payload)
        return event

    def _ticket(self, native_id: str | None) -> WindowTicket:
        self._serial += 1
        return WindowTicket(self.epoch, self._serial, native_id)

    def begin_session(self, native_id: str) -> WindowTicket:
        self._require_connected()
        _session_id(native_id)
        self._clean.pop(native_id, None)
        self._mark_dirty(native_id)
        ticket = self._ticket(native_id)
        self._tickets.pop(native_id, None)
        self._tickets[native_id] = ticket
        if len(self._tickets) > self.limits.max_tickets:
            self._tickets.popitem(last=False)
        return ticket

    def begin_inventory(self) -> WindowTicket:
        self._require_connected()
        self._inventory_ticket = self._ticket(None)
        return self._inventory_ticket

    def is_current(self, ticket: WindowTicket) -> bool:
        if (
            not isinstance(ticket, WindowTicket)
            or not self.connected
            or ticket.epoch != self.epoch
        ):
            return False
        if ticket.session_id is not None and not isinstance(ticket.session_id, str):
            return False
        return (
            self._inventory_ticket is ticket
            if ticket.session_id is None
            else self._tickets.get(ticket.session_id) is ticket
        )

    def mark_session_reconciled(self, ticket: WindowTicket) -> bool:
        """Caller must already have matching reads, ACKs and source/KV fences."""
        if not self.is_current(ticket) or ticket.session_id is None:
            return False
        self._tickets.pop(ticket.session_id)
        self._clean.pop(ticket.session_id, None)
        self._dirty.pop(ticket.session_id, None)
        return True

    def seal_session(self, ticket: WindowTicket) -> SessionCleanProof | None:
        """Caller must first join all original-ticket reads and strict ACKs.

        Synchronously transfer this original ticket into a revocable proof.
        This does not itself verify history/meta/notice or clear runtime dirty.
        """
        if not self.is_current(ticket) or ticket.session_id is None:
            return None
        proof = SessionCleanProof(ticket.epoch, ticket.serial, ticket.session_id)
        self._tickets.pop(ticket.session_id)
        self._dirty.pop(ticket.session_id, None)
        self._clean.pop(ticket.session_id, None)
        self._clean[ticket.session_id] = proof
        if len(self._clean) > self.limits.max_tickets:
            # Revocation of cache authority is not a new native change. Marking
            # evicted clean sessions dirty could make a large inventory loop.
            self._clean.popitem(last=False)
        return proof

    def is_sealed(self, proof: SessionCleanProof) -> bool:
        if (
            not isinstance(proof, SessionCleanProof)
            or not self.connected
            or proof.epoch != self.epoch
            or not isinstance(proof.session_id, str)
        ):
            return False
        return (
            self._clean.get(proof.session_id) is proof
            and proof.session_id not in self._dirty
            and proof.session_id not in self._tickets
        )

    def invalidate_session(self, token: WindowTicket | SessionCleanProof) -> bool:
        """Revoke only this original owner; a stale waiter cannot dirty a new one."""
        if isinstance(token, WindowTicket):
            if token.session_id is None or not self.is_current(token):
                return False
            native_id = token.session_id
            self._tickets.pop(native_id)
        elif self.is_sealed(token):
            native_id = token.session_id
            self._clean.pop(native_id)
        else:
            return False
        self._inventory_ticket = None
        self._mark_dirty(native_id)
        return True

    def release_session_proof(self, proof: SessionCleanProof) -> bool:
        """Forget only an original clean cache capability, not accepted facts.

        Idle owner eviction is not a new native change: it must not dirty a
        previously calibrated session or revoke unrelated inventory work.
        """
        if not self.is_sealed(proof):
            return False
        self._clean.pop(proof.session_id)
        return True

    def release_session_ticket(self, ticket: WindowTicket) -> bool:
        """Release only an original active capability, without claiming clean.

        A bounded state-only read does not join history or notices. It may free
        its active slot, but must preserve dirty state and unrelated inventory,
        proofs, events and epoch. Copied/stale tickets cannot release a successor.
        """
        if not self.is_current(ticket) or ticket.session_id is None:
            return False
        self._tickets.pop(ticket.session_id)
        return True

    def mark_inventory_reconciled(self, ticket: WindowTicket) -> bool:
        """Not a business-complete inventory ACK; only release a stable window."""
        if (
            not self.is_current(ticket)
            or ticket.session_id is not None
            or self._dirty
            or self._tickets
        ):
            return False
        self._inventory_ticket = None
        self.runtime_dirty = False
        self._queue.clear()
        self._bytes = 0
        return True

    def invalidate_inventory(self, ticket: WindowTicket) -> bool:
        """Withdraw only an original inventory attempt, leaving sessions alone."""
        if (
            not isinstance(ticket, WindowTicket)
            or ticket.session_id is not None
            or not self.is_current(ticket)
        ):
            return False
        self._inventory_ticket = None
        self.runtime_dirty = True
        return True
