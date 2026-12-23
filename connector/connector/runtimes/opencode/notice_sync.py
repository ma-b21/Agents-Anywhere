"""One-session native pending -> reliable Host delivery, never whole-session clean."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass

from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_delivery import NoticeDeliveryProtocolError
from connector.runtime_protocol.notice_outbox import (
    NoticeOutboxResyncRequired,
    NoticeSnapshotNotReady,
    ReliableNoticeOutbox,
)
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.identity import (
    SourceIdentityError,
    SourceIdentityStore,
    VerifiedSource,
)
from connector.runtimes.opencode.notice_storage import (
    BudgetedNoticeStore,
    OpenCodeNoticeStorageError,
)
from connector.runtimes.opencode.pending_notices import PendingNoticeReader
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.sessions import _text
from connector.runtimes.opencode.window import LiveEventWindow, WindowTicket

MAX_DRAIN_BATCHES = 8
_SAFE_ERRORS = (
    SourceIdentityError,
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
    NoticeOutboxResyncRequired,
    NoticeDeliveryProtocolError,
    OpenCodeNoticeStorageError,
)


@dataclass(frozen=True, slots=True)
class NoticeReconcileResult:
    session_id: str
    permission_count: int
    form_count: int
    delivery_requests: int
    checkpointed_notices: int
    rejected_notices: int
    superseded_notices: int
    snapshot_ready: bool


@dataclass(frozen=True, slots=True)
class _Attempt:
    ticket: WindowTicket


class NoticeReconciler:
    """One owner per storage key; caller bounds owners and waiting tasks.

    Lock order: session -> outbox send -> runtime-wide publication. Never call
    reconcile while holding publication_lock. No tasks/retry queues are created.
    snapshot() proves only the last still-registered original read ticket;
    clearing that ticket revokes access, not authority for a long-lived RPC cache.
    """

    def __init__(
        self,
        *,
        client: OpenCodeClient,
        host: RuntimeInstanceHost,
        identity: SourceIdentityStore,
        source: VerifiedSource,
        window: LiveEventWindow,
        native_session_id: str,
        runtime_id: str,
        session_lock: asyncio.Lock,
        publication_lock: asyncio.Lock,
        notice_store: BudgetedNoticeStore | None = None,
        interactions_enabled=False,
    ):
        if (
            not isinstance(session_lock, asyncio.Lock)
            or not isinstance(publication_lock, asyncio.Lock)
            or session_lock is publication_lock
        ):
            raise ValueError("OpenCode notices require distinct runtime-owned locks")
        OpenCodeClient._session_path(native_session_id)
        self._host = host
        self._runtime_id = _text(runtime_id, limit=128)
        self._native_session_id = native_session_id
        self._session_lock, self._publication_lock = session_lock, publication_lock
        self._reader = PendingNoticeReader(
            client=client,
            interactions_enabled=interactions_enabled,
            identity=identity,
            source=source,
            window=window,
            runtime_id=runtime_id,
        )
        identity.assert_current(source)
        identity.assert_endpoint(source, client.endpoint.url)
        self._host_scope = self._host_binding()
        self._session_id = identity.session_id(source, native_session_id)
        self._attempt = None
        self._snapshot_attempt = None
        self._requests = 0
        key = json.dumps(
            [self._host_scope[-1], runtime_id, source.generation, self._session_id],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self._key = "opencode.notices." + hashlib.sha256(key.encode()).hexdigest()
        if notice_store is not None:
            if not isinstance(notice_store, BudgetedNoticeStore):
                raise TypeError("OpenCode notices require a budgeted storage owner")
            notice_store.assert_binding(host.runtime_kv, identity, source)
        failed = False
        try:
            self._outbox = ReliableNoticeOutbox(
                notice_store if notice_store is not None else host.runtime_kv,
                self._key,
                session_id=self._session_id,
                runtime_id=runtime_id,
                source_namespace=host.session_namespace,
                deliver=self._deliver,
            )
        except OpenCodeNoticeStorageError:
            raise
        except Exception:  # noqa: BLE001 -- storage paths/errors stay local
            failed = True
        if failed:
            raise OpenCodeProjectionUnavailable()

    def _host_binding(self):
        host = self._host
        if (
            not isinstance(host, RuntimeInstanceHost)
            or host.instance.runtime_type != "opencode"
            or host.instance.runtime_id != self._runtime_id
        ):
            raise ValueError("OpenCode notices require their matching scoped Host")
        return (
            host.connector_id,
            host.instance.runtime_type,
            host.instance.runtime_id,
            host.source_key,
            host.session_namespace,
        )

    def _check(self, ticket):
        self._reader._check(self._native_session_id, ticket)
        if self._host_binding() != self._host_scope:
            raise OpenCodeCalibrationChanged()

    def _check_attempt(self, attempt):
        if attempt is None or self._attempt is not attempt:
            raise OpenCodeCalibrationChanged()
        self._check(attempt.ticket)

    def invalidate(self) -> None:
        """IO-free owner revocation; it cannot undo an already-sent request."""
        self._attempt = self._snapshot_attempt = None
        self._outbox.invalidate()

    async def _deliver(self, items):
        attempt = self._attempt
        self._check_attempt(attempt)
        async with self._publication_lock:
            self._check_attempt(attempt)
            self._requests += 1
            failed = False
            try:
                results = await self._host.publish_notice_delivery("opencode", items)
            except Exception:  # noqa: BLE001 -- never expose Host credentials
                failed = True
            self._check_attempt(attempt)
            if failed:
                raise OpenCodeProjectionUnavailable()
            return results

    def _ready(self):
        try:
            self._outbox.authoritative_snapshot()
        except NoticeSnapshotNotReady:
            return False
        return True

    async def reconcile(self, *, ticket: WindowTicket) -> NoticeReconcileResult:
        async with self._session_lock:
            # A waiter does not own/invalidate somebody else's ongoing attempt.
            self._check(ticket)
            self.invalidate()
            attempt = _Attempt(ticket)
            self._attempt = attempt
            self._requests = 0
            baseline = None

            async def pending():
                nonlocal baseline
                self._check_attempt(attempt)
                baseline = await self._reader.read(
                    self._native_session_id,
                    ticket=ticket,
                    guard=lambda: self._check_attempt(attempt),
                )
                self._check_attempt(attempt)
                return baseline.notices()

            failed = False
            try:
                await self._outbox.reconcile(pending)
                self._check_attempt(attempt)
                checkpointed = rejected = superseded = 0
                ready = self._ready()
                for _ in range(MAX_DRAIN_BATCHES):
                    if ready:
                        break
                    self._check_attempt(attempt)
                    report = await self._outbox.drain()
                    self._check_attempt(attempt)
                    checkpointed += report.checkpointed
                    rejected += len(report.rejected)
                    superseded += len(report.superseded)
                    await asyncio.sleep(0)
                    self._check_attempt(attempt)
                    ready = self._ready()
                    if (
                        report.needs_resync
                        or rejected
                        or superseded
                        or not report.checkpointed
                    ):
                        break
                await asyncio.sleep(0)
                self._check_attempt(attempt)
                if ready:
                    self._snapshot_attempt = attempt
                return NoticeReconcileResult(
                    self._session_id,
                    baseline.permission_count,
                    baseline.form_count,
                    self._requests,
                    checkpointed,
                    rejected,
                    superseded,
                    ready,
                )
            except _SAFE_ERRORS:
                if self._attempt is attempt:
                    self.invalidate()
                raise
            except Exception:  # noqa: BLE001 -- sanitize local storage failures
                failed = True
            except BaseException:
                if self._attempt is attempt:
                    self.invalidate()
                raise
            if failed:
                if self._attempt is attempt:
                    self.invalidate()
                raise OpenCodeProjectionUnavailable()

    def snapshot(self) -> dict:
        """Current calibration evidence only; no replacement read ticket input."""
        attempt = self._snapshot_attempt
        if attempt is None:
            raise NoticeSnapshotNotReady("Notice snapshot is not ready")
        failed = False
        try:
            self._check_attempt(attempt)
            value = self._outbox.authoritative_snapshot()
            self._check_attempt(attempt)
            return value
        except _SAFE_ERRORS:
            self.invalidate()
            raise
        except Exception:  # noqa: BLE001 -- no local storage details
            failed = True
        if failed:
            self.invalidate()
            raise NoticeSnapshotNotReady("Notice snapshot is not ready")
