"""Bounded latest-per-notice intent/checkpoint storage for one OpenCode scope.

One runtime owner must hold one instance for each storage key; the JSON KV's
object-local lock is not a multi-process transaction lock. No worker is started
here: a provider must reconnect, reconcile native pending state, then drain.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol.errors import RuntimeUnavailableError
from connector.runtime_protocol.notice_delivery import (
    MAX_DELIVERY_BYTES,
    MAX_DELIVERY_ITEMS,
    MAX_SAFE_INTEGER,
    SETTLED_NOTICE_STATUSES,
    NoticeDeliveryProtocolError,
    canonical_json,
    delivery_request,
    request_digest,
    validate_delivery_response,
    validate_notice,
)
from connector.runtime_protocol.notice_snapshot_contract import validate_notice_snapshot

DeliverySender = Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]]
PendingReconciler = Callable[[], Awaitable[list[dict[str, Any]]]]


class NoticeOutboxResyncRequired(RuntimeError):
    """The caller must fetch authoritative native state before further drain."""


class NoticeOutboxIdentityConflict(NoticeOutboxResyncRequired):
    """A settled identity reappeared in the same stable native source."""

    code = "native_identity_conflict"


class NoticeSnapshotNotReady(RuntimeUnavailableError):
    """Read unavailable while calibration/delivery is pending; never resets it."""

    code = "notice_snapshot_not_ready"


@dataclass(frozen=True, slots=True)
class NoticeDeliveryReport:
    checkpointed: int
    rejected: tuple[dict[str, Any], ...]
    needs_resync: bool
    superseded: tuple[dict[str, Any], ...] = ()


class ReliableNoticeOutbox:
    """Atomic local intent before send, CAS checkpoint only after strict ACK.

    Bounds include acknowledged entries/tombstones, not merely queued notices.
    At capacity admission fails explicitly and requires native resynchronization;
    open notices are never evicted. ``compact_settled`` fences delivery until
    native reconcile establishes a fresh server lease. This is not an event log.
    """

    def __init__(
        self,
        store: JsonKeyValueStore,
        key: str,
        *,
        session_id: str,
        runtime_id: str,
        source_namespace: str,
        deliver: DeliverySender,
        max_notices: int = 512,
        max_facts: int = 4096,
        max_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        if (
            type(max_notices) is not int
            or max_notices < 1
            or type(max_facts) is not int
            or max_facts < 1
            or type(max_bytes) is not int
            or max_bytes < 1024
        ):
            raise ValueError("Invalid notice outbox bounds")
        self._store, self._key, self._deliver = store, key, deliver
        self._scope = {
            "runtime": "opencode",
            "runtimeId": runtime_id,
            "sessionId": session_id,
            "sourceNamespace": source_namespace,
        }
        delivery_request(
            [{**self._scope, "deliveryId": "scope-validation", "operation": "admit"}]
        )
        self._max_notices, self._max_bytes = max_notices, max_bytes
        self._max_facts = max_facts
        self._lock = threading.RLock()
        self._send_lock = asyncio.Lock()
        self._ready = False  # Never trust a previous process's ready flag.
        self._reconcile_epoch = 0
        loaded = store.get(key)
        self._state: dict[str, Any] = (
            copy.deepcopy(dict(loaded))
            if loaded is not None
            else {
                "version": 1,
                "scope": self._scope,
                "leaseId": None,
                "needsResync": True,
                "entries": {},
                "facts": {},
            }
        )
        self._validate_state()

    @property
    def needs_resync(self) -> bool:
        with self._lock:
            return not self._ready or self._state["needsResync"]

    def invalidate(self) -> None:
        """Revoke in-memory readiness without IO, including during cancellation.

        The owning coordinator must also fence its in-flight sender/attempt.
        This alone cannot retract a request already accepted by the server.
        """
        with self._lock:
            self._fence()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def authoritative_snapshot(self) -> dict[str, Any]:
        """Atomically copy one persisted, calibrated and fully ACKed view.

        Reading never fences delivery or rotates a lease. Dirty intent is not
        authority until acknowledged; callers may retry after the next drain.
        """
        with self._lock:
            state = self._state
            if (
                self.needs_resync
                or state["leaseId"] is None
                or any(entry["dirty"] for entry in state["entries"].values())
            ):
                raise NoticeSnapshotNotReady("Notice snapshot is not ready")
            pending, watermarks = [], []
            for notice_id, entry in state["entries"].items():
                settled = entry["notice"]["status"] in SETTLED_NOTICE_STATUSES
                watermarks.append(
                    {
                        "noticeId": notice_id,
                        "revision": entry["revision"],
                        "settled": settled,
                    }
                )
                if not settled:
                    pending.append(copy.deepcopy(entry["notice"]))
            watermarks.extend(
                {"noticeId": notice_id, "revision": fact["revision"], "settled": True}
                for notice_id, fact in state["facts"].items()
            )
            return validate_notice_snapshot(
                {
                    "version": 1,
                    "scope": dict(self._scope),
                    "leaseId": state["leaseId"],
                    "complete": True,
                    "notices": pending,
                    "watermarks": watermarks,
                }
            )

    def put(self, notice: dict[str, Any]) -> int:
        """Persist the latest native observation, assigning a local revision."""
        with self._lock:
            candidate = copy.deepcopy(self._state)
            try:
                revision = self._put_into(candidate, notice)
            except NoticeOutboxResyncRequired:
                self._require_resync()
                raise
            if not self._within_bounds(candidate):
                self._require_resync()
                raise NoticeOutboxResyncRequired(
                    "Notice outbox capacity exceeded; native resync required"
                )
            self._persist(candidate)
            return revision

    def require_reconcile(self) -> None:
        """Fence sends immediately on loss of the native/server connection."""
        with self._lock:
            self._require_resync()

    def compact_settled(self) -> int:
        """Drop terminal bodies, never revision/settled identity facts."""
        with self._lock:
            self._fence()
            candidate = copy.deepcopy(self._state)
            terminal = [
                key
                for key, entry in candidate["entries"].items()
                if entry["notice"].get("status") in SETTLED_NOTICE_STATUSES
            ]
            for key in terminal:
                self._compact_into(candidate, key)
            candidate["needsResync"] = True
            if not self._within_bounds(candidate):
                self._require_resync()
                raise NoticeOutboxResyncRequired(
                    "Notice identity facts reached capacity; source recovery required"
                )
            self._persist(candidate)
            return len(terminal)

    async def reconcile(self, native_pending: PendingReconciler) -> None:
        """Admit/reset, fetch native pending, force a complete baseline resend.

        Admission alone never makes the outbox ready. Every reconnect rotates
        the scope lease, fencing delayed requests from the previous generation.
        Frontends must treat a new lease as a replacement live notice set.
        """
        async with self._send_lock:
            with self._lock:
                self._require_resync()
                reconcile_epoch = self._reconcile_epoch
            admitted = await self._control("admit")
            lease = await self._control("reset", lease_id=admitted)
            with self._lock:
                candidate = copy.deepcopy(self._state)
                candidate["leaseId"] = lease
                self._persist(candidate)
                before = copy.deepcopy(self._state["entries"])
            # A failed/cancelled native read leaves the persisted lease but not
            # the readiness/checkpoint. A subsequent attempt rotates it again.
            pending = await native_pending()
            if not isinstance(pending, list):
                raise NoticeDeliveryProtocolError(
                    "Native pending reconcile must return a complete list"
                )
            if len(pending) > self._max_notices:
                raise NoticeOutboxResyncRequired(
                    "Native pending baseline exceeds notice outbox capacity"
                )
            native: dict[str, dict[str, Any]] = {}
            native_bytes = 0
            for notice in pending:
                normalized = self._normalize(notice, 1)
                if (
                    normalized.get("status") in SETTLED_NOTICE_STATUSES
                    or normalized["noticeId"] in native
                ):
                    raise NoticeDeliveryProtocolError(
                        "Native reconcile contains terminal or duplicate notices"
                    )
                native_bytes += len(canonical_json(normalized))
                if native_bytes > self._max_bytes:
                    raise NoticeOutboxResyncRequired(
                        "Native pending baseline exceeds notice outbox byte budget"
                    )
                native[normalized["noticeId"]] = notice
            with self._lock:
                if reconcile_epoch != self._reconcile_epoch:
                    raise NoticeOutboxResyncRequired(
                        "Notice connection changed during native reconcile"
                    )
                candidate = copy.deepcopy(self._state)
                entries = candidate["entries"]
                # A new generation permits reclaiming old terminal checkpoints.
                # Concurrent observations win over the possibly stale snapshot.
                for notice_id, old in before.items():
                    if entries.get(notice_id) != old:
                        continue
                    if old["notice"].get("status") in SETTLED_NOTICE_STATUSES:
                        self._compact_into(candidate, notice_id)
                    elif notice_id not in native:
                        settled = {
                            **old["notice"],
                            "status": "resolved",
                            "actions": [],
                            "responseRequired": False,
                            "blocking": None,
                        }
                        self._put_into(candidate, settled)
                for notice_id, notice in native.items():
                    current = entries.get(notice_id)
                    if current is not None and current != before.get(notice_id):
                        continue
                    self._put_into(candidate, notice)
                for entry in entries.values():
                    entry["dirty"] = True
                    entry["deliveryId"] = uuid.uuid4().hex
                candidate["needsResync"] = False
                if not self._within_bounds(candidate):
                    self._require_resync()
                    raise NoticeOutboxResyncRequired(
                        "Native pending baseline exceeds notice outbox capacity"
                    )
                self._persist(candidate)
                self._ready = True

    async def drain(self) -> NoticeDeliveryReport:
        """One bounded batch; no implicit retries and no fallback queue."""
        async with self._send_lock:
            with self._lock:
                if self.needs_resync or self._state["leaseId"] is None:
                    raise NoticeOutboxResyncRequired(
                        "Reconcile native pending notices before delivery"
                    )
                items: list[dict[str, Any]] = []
                for entry in self._state["entries"].values():
                    if not entry["dirty"]:
                        continue
                    item = {
                        **self._scope,
                        "deliveryId": entry["deliveryId"],
                        "operation": "upsert",
                        "leaseId": self._state["leaseId"],
                        "notice": copy.deepcopy(entry["notice"]),
                    }
                    proposed = [*items, item]
                    if (
                        len(proposed) > MAX_DELIVERY_ITEMS
                        or len(
                            canonical_json({"deliveryVersion": 1, "items": proposed})
                        )
                        > MAX_DELIVERY_BYTES
                    ):
                        break
                    items = proposed
                if not items:
                    return NoticeDeliveryReport(0, (), False)
            results = await self._deliver(copy.deepcopy(items))
            validate_delivery_response(
                {"deliveryVersion": 1, "results": results}, items
            )
            rejected = tuple(
                result for result in results if result["outcome"] == "rejected"
            )
            superseded = tuple(
                result for result in results if result["outcome"] == "superseded"
            )
            with self._lock:
                candidate = copy.deepcopy(self._state)
                count = 0
                for item, result in zip(items, results, strict=True):
                    if result["outcome"] == "superseded":
                        candidate["needsResync"] = True
                        continue
                    if result["outcome"] == "rejected":
                        if result["code"] in {
                            "reconcile_required",
                            "capacity_exceeded",
                            "version_conflict",
                        }:
                            candidate["needsResync"] = True
                        continue
                    entry = candidate["entries"].get(item["notice"]["noticeId"])
                    # An older HTTP completion must never checkpoint a newer
                    # local update made while awaiting that HTTP response.
                    if (
                        candidate["leaseId"] == item["leaseId"]
                        and entry is not None
                        and entry["deliveryId"] == item["deliveryId"]
                        and request_digest(entry["notice"])
                        == request_digest(item["notice"])
                    ):
                        entry["dirty"] = False
                        count += 1
                if candidate["needsResync"]:
                    self._fence()
                self._persist(candidate)
                return NoticeDeliveryReport(
                    count, rejected, self.needs_resync, superseded
                )

    async def _control(self, operation: str, *, lease_id: str | None = None) -> str:
        item = {**self._scope, "deliveryId": uuid.uuid4().hex, "operation": operation}
        if lease_id is not None:
            item["leaseId"] = lease_id
        results = await self._deliver([item])
        validate_delivery_response({"deliveryVersion": 1, "results": results}, [item])
        result = results[0]
        if result["outcome"] != "admitted":
            raise NoticeOutboxResyncRequired(
                f"Notice lease {operation} rejected: {result.get('code', 'unknown')}"
            )
        return result["leaseId"]

    def _normalize(self, notice: dict[str, Any], revision: int) -> dict[str, Any]:
        def project(value: Any) -> Any:
            if isinstance(value, dict):
                return {
                    key: project(child)
                    for key, child in value.items()
                    if key not in {"turnId", "turn_id"}
                }
            if isinstance(value, list):
                return [project(child) for child in value]
            return value

        if not isinstance(notice, dict) or not isinstance(notice.get("source"), dict):
            raise NoticeDeliveryProtocolError("Invalid native notice")
        value = project(copy.deepcopy(notice))
        value["source"] = {
            **value["source"],
            "runtime": "opencode",
            "runtimeId": self._scope["runtimeId"],
        }
        value["revision"] = revision
        validate_notice(value, self._scope["sessionId"])
        return value

    def _put_into(self, state: dict[str, Any], notice: dict[str, Any]) -> int:
        value = self._normalize(notice, 1)
        previous = state["entries"].get(value["noticeId"])
        fact = state["facts"].get(value["noticeId"])
        revision = previous["revision"] if previous else fact["revision"] if fact else 1
        value["revision"] = revision
        if previous and value == previous["notice"]:
            return revision
        if fact and request_digest(value) == fact["digest"]:
            return revision
        if previous or fact:
            if (
                fact is not None
                or previous["notice"].get("status") in SETTLED_NOTICE_STATUSES
            ) and value.get("status") not in SETTLED_NOTICE_STATUSES:
                raise NoticeOutboxIdentityConflict(
                    "native_identity_conflict: a settled native notice identity cannot reopen"
                )
            revision += 1
            if revision > MAX_SAFE_INTEGER:
                raise NoticeOutboxResyncRequired("Notice revision exhausted")
            value["revision"] = revision
        state["entries"][value["noticeId"]] = {
            "notice": value,
            "revision": revision,
            "deliveryId": uuid.uuid4().hex,
            "dirty": True,
        }
        state["facts"].pop(value["noticeId"], None)
        return revision

    def _require_resync(self) -> None:
        self._fence()
        candidate = copy.deepcopy(self._state)
        candidate["needsResync"] = True
        self._persist(candidate)

    def _fence(self) -> None:
        self._ready = False
        self._reconcile_epoch += 1

    def _compact_into(self, state: dict[str, Any], notice_id: str) -> None:
        entry = state["entries"].pop(notice_id)
        state["facts"][notice_id] = {
            "revision": entry["revision"],
            "settled": True,
            "digest": request_digest(entry["notice"]),
        }

    def _within_bounds(self, state: dict[str, Any]) -> bool:
        return (
            len(state["entries"]) <= self._max_notices
            and len(state["facts"]) <= self._max_facts
            and len(canonical_json(state)) <= self._max_bytes
        )

    def _persist(self, state: dict[str, Any]) -> None:
        # Persist first: if disk replacement fails, the in-memory checkpoint
        # remains unchanged. A crash after server ACK is safely replayable.
        try:
            self._store.set(self._key, state)
        except Exception:
            self._fence()
            raise
        self._state = state

    def _validate_state(self) -> None:
        state = self._state
        if (
            state.keys()
            != {"version", "scope", "leaseId", "needsResync", "entries", "facts"}
            or type(state["version"]) is not int
            or state["version"] != 1
            or state["scope"] != self._scope
            or type(state["needsResync"]) is not bool
            or not isinstance(state["entries"], dict)
            or not isinstance(state["facts"], dict)
        ):
            raise NoticeDeliveryProtocolError(
                "Invalid or mismatched notice outbox state"
            )
        lease = state["leaseId"]
        if lease is not None and (
            not isinstance(lease, str)
            or len(lease) != 64
            or any(c not in "0123456789abcdef" for c in lease)
        ):
            raise NoticeDeliveryProtocolError("Invalid persisted notice lease")
        for notice_id, entry in state["entries"].items():
            if (
                not isinstance(entry, dict)
                or entry.keys() != {"notice", "revision", "deliveryId", "dirty"}
                or type(entry["dirty"]) is not bool
                or not isinstance(entry["deliveryId"], str)
                or len(entry["deliveryId"]) != 32
                or any(c not in "0123456789abcdef" for c in entry["deliveryId"])
            ):
                raise NoticeDeliveryProtocolError(
                    "Invalid persisted notice outbox entry"
                )
            value = self._normalize(entry["notice"], entry["revision"])
            if (
                value != entry["notice"]
                or value["noticeId"] != notice_id
                or entry["revision"] != value["revision"]
            ):
                raise NoticeDeliveryProtocolError(
                    "Invalid persisted notice outbox revision or identity"
                )
        for notice_id, fact in state["facts"].items():
            if (
                not isinstance(notice_id, str)
                or not 1 <= len(notice_id) <= 256
                or notice_id in state["entries"]
                or not isinstance(fact, dict)
                or fact.keys() != {"revision", "settled", "digest"}
                or type(fact["revision"]) is not int
                or not 1 <= fact["revision"] <= MAX_SAFE_INTEGER
                or fact["settled"] is not True
                or not isinstance(fact["digest"], str)
                or len(fact["digest"]) != 64
                or any(c not in "0123456789abcdef" for c in fact["digest"])
            ):
                raise NoticeDeliveryProtocolError(
                    "Invalid persisted terminal notice identity fact"
                )
        if not self._within_bounds(state):
            raise NoticeOutboxResyncRequired(
                "Persisted notice outbox exceeds configured bounds"
            )
