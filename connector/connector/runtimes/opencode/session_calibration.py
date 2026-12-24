"""One bounded session read/ACK join; no scheduler, subscription or RPC wiring."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from connector.runtime_protocol import SessionState
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtime_protocol.notice_snapshot_contract import (
    NoticeSnapshotError,
    validate_notice_snapshot,
)
from connector.runtimes.opencode.checkpoints import OpenCodeCheckpointError
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.errors import OpenCodeIncompleteError
from connector.runtimes.opencode.history_sync import HistoryReconciler
from connector.runtimes.opencode.notice_sync import _SAFE_ERRORS, NoticeReconciler
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
    SessionReconciler,
)
from connector.runtimes.opencode.sessions import _text
from connector.runtimes.opencode.timeline_index import LayoutCommit, OpenCodeIndexError
from connector.runtimes.opencode.window import WindowTicket

MAX_CACHED_SNAPSHOT_BYTES = 1024 * 1024
MAX_CACHED_STATE_BYTES = 32 * 1024
_KNOWN_ERRORS = (
    *_SAFE_ERRORS,
    OpenCodeCheckpointError,
    OpenCodeIndexError,
    OpenCodeIncompleteError,
    NoticeSnapshotError,
    NoticeSnapshotNotReady,
)


@dataclass(frozen=True, slots=True)
class SessionCalibrationResult:
    session_id: str
    ready: bool
    reason: str | None
    meta_acknowledged: bool
    history_read_complete: bool
    history_representation_complete: bool | None
    notice_snapshot_ready: bool
    state_calibrated: bool | None
    controls_only: bool = False

    @property
    def has_snapshots(self) -> bool:
        return self.ready or self.controls_only


@dataclass(frozen=True, slots=True)
class _Attempt:
    ticket: WindowTicket


class SessionCalibrationOwner:
    """Caller owns admission, aggregate memory, waiting tasks and cancellation.

    All owners of an index share history_lock, and all runtime publishers share
    publication_lock. session_lock covers this entire join, not notice's private
    lock. No caller may hold publication_lock while invoking reconcile(). Ready
    means complete reads/ACKs, not a native transaction or certain session state.
    The snapshot budget covers one frozen notice value, not the outbox or total
    owner memory. This owner creates no tasks and never cleans runtime inventory.
    """

    def __init__(
        self,
        *,
        client,
        index,
        host,
        identity,
        source,
        window,
        native_session_id: str,
        runtime_id: str,
        session_lock: asyncio.Lock,
        history_lock: asyncio.Lock,
        publication_lock: asyncio.Lock,
        snapshot_bytes: int = MAX_CACHED_SNAPSHOT_BYTES,
        notice_store=None,
        on_notice_ready=None,
        interactions_enabled=False,
    ):
        locks = (session_lock, history_lock, publication_lock)
        if (
            not all(isinstance(lock, asyncio.Lock) for lock in locks)
            or len({id(lock) for lock in locks}) != 3
        ):
            raise ValueError("OpenCode calibration requires three distinct owned locks")
        if (
            type(snapshot_bytes) is not int
            or not 1 <= snapshot_bytes <= MAX_CACHED_SNAPSHOT_BYTES
        ):
            raise ValueError("Invalid OpenCode calibration snapshot budget")
        OpenCodeClient._session_path(native_session_id)
        self._client, self._index, self._host = client, index, host
        self._identity, self._source, self._window = identity, source, window
        self._originals = (client, index, host, identity, source, window)
        self._native_session_id = native_session_id
        self._runtime_id = _text(runtime_id, limit=128)
        self._host_scope = self._host_binding()
        if index._identity is not identity:
            raise ValueError("OpenCode calibration requires its index's source owner")
        self._session_id = identity.session_id(source, native_session_id)
        self._session_lock = session_lock
        self._snapshot_bytes = snapshot_bytes
        self._interactions_enabled = interactions_enabled
        self._on_notice_ready = on_notice_ready
        self._generation = 0
        self._attempt = self._proof = self._layout = self._snapshot = None
        self._state_snapshot = None
        self._controls_ticket = None
        self._meta = SessionReconciler(
            client=client,
            host=host,
            identity=identity,
            source=source,
            window=window,
            runtime_id=runtime_id,
            publication_lock=publication_lock,
        )
        self._history = HistoryReconciler(
            client=client,
            index=index,
            host=host,
            source=source,
            window=window,
            runtime_id=runtime_id,
            history_lock=history_lock,
            publication_lock=publication_lock,
        )
        self._notices = NoticeReconciler(
            client=client,
            host=host,
            identity=identity,
            source=source,
            window=window,
            native_session_id=native_session_id,
            runtime_id=runtime_id,
            session_lock=asyncio.Lock(),
            publication_lock=publication_lock,
            notice_store=notice_store,
            interactions_enabled=interactions_enabled,
        )
        self._check_scope()

    def _host_binding(self):
        host = self._host
        if (
            not isinstance(host, RuntimeInstanceHost)
            or host.instance.runtime_type != "opencode"
            or host.instance.runtime_id != self._runtime_id
        ):
            raise ValueError("OpenCode calibration requires its matching scoped Host")
        return (
            host.connector_id,
            host.instance.runtime_type,
            host.instance.runtime_id,
            host.source_key,
            host.session_namespace,
        )

    def _check_scope(self):
        if (
            any(
                current is not original
                for current, original in zip(
                    (
                        self._client,
                        self._index,
                        self._host,
                        self._identity,
                        self._source,
                        self._window,
                    ),
                    self._originals,
                    strict=True,
                )
            )
            or self._index._identity is not self._identity
        ):
            raise OpenCodeCalibrationChanged()
        self._meta._check_scope()
        self._index._check(self._source)
        if self._host_binding() != self._host_scope:
            raise OpenCodeCalibrationChanged()

    def _check_layout(self):
        layout = self._layout
        if not isinstance(layout, LayoutCommit):
            raise OpenCodeCalibrationChanged()
        self._index._execute(
            self._source,
            lambda conn, head: self._index._layout_commit(
                conn, head, self._source, self._session_id, layout
            ),
        )

    def _check_attempt(self, attempt, *, sealed=False):
        if attempt is None or self._attempt is not attempt:
            raise OpenCodeCalibrationChanged()
        self._check_scope()
        if not (
            self._window.is_sealed(self._proof)
            if sealed
            else self._window.is_current(attempt.ticket)
        ):
            raise OpenCodeCalibrationChanged()
        if self._layout is not None:
            self._check_layout()

    def check_snapshot_attempt(self, attempt):
        # A known representation gap does not make an acknowledged state and
        # pending snapshot unusable. Retain the exact active ticket in this
        # case. It is revoked by the next durable change, never marked clean
        # and cannot authorize live preview writes.
        if self._controls_ticket is not None:
            if attempt is None or self._controls_ticket is not attempt.ticket:
                raise OpenCodeCalibrationChanged()
            self._check_attempt(attempt)
        else:
            self._check_attempt(attempt, sealed=True)

    def _release_snapshots(self):
        if self._controls_ticket is not None:
            self._originals[-1].release_session_ticket(self._controls_ticket)
        elif self._proof is not None:
            self._originals[-1].release_session_proof(self._proof)
        elif self._attempt is not None:
            raise OpenCodeCalibrationChanged()
        self._attempt = self._proof = self._layout = self._snapshot = None
        self._state_snapshot = self._controls_ticket = None
        self._notices.invalidate()

    def _discard(self, attempt):
        if attempt is not None and self._attempt is attempt:
            token = self._proof if self._proof is not None else attempt.ticket
            self._attempt = self._proof = self._layout = self._snapshot = None
            self._state_snapshot = self._controls_ticket = None
            self._originals[-1].invalidate_session(token)
            self._notices.invalidate()

    def invalidate(self) -> None:
        """IO-free revocation, including calls already queued for the overall lock.

        Runtime must separately cancel AND await its owned tasks. Already accepted
        disk facts are retained. Stale attempts cannot revoke a replacement token.
        """
        self._generation += 1
        self._discard(self._attempt)

    def release_cache(self) -> None:
        """IO-free idle eviction, not a new native change or discarded ACK.

        Never use this to abandon in-flight work. Runtime cancellation/recovery
        still needs invalidate(), which marks its original session dirty.
        """
        if self._session_lock.locked():
            raise OpenCodeCalibrationChanged()
        self._release_snapshots()
        self._generation += 1

    def _freeze(self, value):
        frozen = self._freeze_json(value, self._snapshot_bytes)
        if frozen is not None:
            validate_notice_snapshot(value)
        return frozen

    @staticmethod
    def _freeze_json(value, limit):
        encoded = bytearray()
        for chunk in json.JSONEncoder(
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).iterencode(value):
            if len(chunk) > limit:
                return None
            raw = chunk.encode("utf-8")
            if len(encoded) + len(raw) > limit:
                return None
            encoded.extend(raw)
        return bytes(encoded)

    async def publish_state(self) -> None:
        """Strict meta/source/state ACK only; never history/notice authority.

        The same session lock excludes full calibration. Admission is the pool's
        job. Releasing this active ticket does not clean dirty state or revoke
        inventory: a scheduler must track state work separately from full dirty.
        """
        generation = self._generation
        async with self._session_lock:
            if generation != self._generation:
                raise OpenCodeCalibrationChanged()
            self._check_scope()
            # Starting a light read may forget a former full cache, but it is
            # not itself a native change. Do not invalidate unrelated inventory.
            if self._attempt is not None:
                self._release_snapshots()
            attempt = _Attempt(self._window.begin_session(self._native_session_id))
            self._attempt = attempt
            failed = False
            try:
                self._check_attempt(attempt)
                meta = await self._meta.reconcile(
                    self._native_session_id,
                    ticket=attempt.ticket,
                    guard=lambda: self._check_attempt(attempt),
                )
                self._check_attempt(attempt)
                if (
                    meta.meta.session_id != self._session_id
                    or meta.state.session_id != self._session_id
                    or meta.ticket is not attempt.ticket
                ):
                    raise OpenCodeCalibrationChanged()
                if not meta.projections_acknowledged:
                    raise OpenCodeProjectionUnavailable()
            except _KNOWN_ERRORS:
                raise
            except Exception:  # noqa: BLE001 -- no raw Host/local context escapes
                failed = True
            finally:
                self._originals[-1].release_session_ticket(attempt.ticket)
                if self._attempt is attempt:
                    self._attempt = self._proof = self._layout = self._snapshot = None
                    self._state_snapshot = None
            if failed:
                raise OpenCodeProjectionUnavailable()

    async def reconcile(self) -> SessionCalibrationResult:
        generation = self._generation
        async with self._session_lock:
            if generation != self._generation:
                raise OpenCodeCalibrationChanged()
            self._check_scope()
            self._discard(self._attempt)
            attempt = _Attempt(self._window.begin_session(self._native_session_id))
            self._attempt = attempt
            failed = False
            completed = False
            try:
                result = await self._reconcile(attempt)
                completed = result.has_snapshots
                return result
            except _KNOWN_ERRORS:
                raise
            except Exception:  # noqa: BLE001 -- no raw Host/local context escapes
                failed = True
            finally:
                # Also handles cancellation and seal-tail failures; no storage IO.
                if not completed:
                    self._discard(attempt)
            if failed:
                raise OpenCodeProjectionUnavailable()

    async def _reconcile(self, attempt):
        meta_ack = history_complete = notice_ready = False
        representation = state_calibrated = None

        def result(reason, *, controls_only=False):
            return SessionCalibrationResult(
                self._session_id,
                reason is None,
                reason,
                meta_ack,
                history_complete,
                representation,
                notice_ready,
                state_calibrated,
                controls_only,
            )

        self._check_attempt(attempt)
        meta = await self._meta.reconcile(
            self._native_session_id,
            ticket=attempt.ticket,
            guard=lambda: self._check_attempt(attempt),
        )
        self._check_attempt(attempt)
        if (
            meta.meta.session_id != self._session_id
            or meta.state.session_id != self._session_id
            or meta.ticket is not attempt.ticket
        ):
            raise OpenCodeCalibrationChanged()
        meta_ack = meta.projections_acknowledged
        state_calibrated = meta.state.metadata["stateCalibrated"]
        if not meta_ack:
            return result("meta_incomplete")
        frozen = None

        async def read_notices():
            nonlocal frozen, notice_ready
            notices = await self._notices.reconcile(ticket=attempt.ticket)
            self._check_attempt(attempt)
            if notices.session_id != self._session_id:
                raise OpenCodeCalibrationChanged()
            notice_ready = notices.snapshot_ready
            if not notice_ready:
                return result("notice_incomplete")
            try:
                snapshot = self._notices.snapshot()
            except NoticeSnapshotNotReady:
                self._check_attempt(attempt)
                notice_ready = False
                return result("notice_incomplete")
            self._check_attempt(attempt)
            if snapshot["scope"] != {
                "runtime": "opencode",
                "runtimeId": self._runtime_id,
                "sessionId": self._session_id,
                "sourceNamespace": self._host_scope[-1],
            }:
                raise OpenCodeCalibrationChanged()
            count = notices.permission_count + notices.form_count
            if len(snapshot["notices"]) != count or meta.state.metadata[
                "blockingPending"
            ] is not bool(count):
                return result("pending_mismatch")
            frozen = self._freeze(snapshot)
            if frozen is None:
                return result("snapshot_capacity")
            return None

        # Native permission prompts and forms must be actionable while an
        # imported timeline is still backfilling. Publish only a validated,
        # non-empty, ACKed snapshot held by the original live ticket. It is
        # neither a complete history nor authority for a live preview.
        if self._interactions_enabled and meta.state.metadata["blockingPending"]:
            failure = await read_notices()
            if failure is not None:
                return failure
            self._controls_ticket = attempt.ticket
            self._snapshot = frozen
            if self._on_notice_ready is not None:
                self._on_notice_ready()
        try:
            history = await self._history.reconcile(
                self._native_session_id,
                ticket=attempt.ticket,
            )
        except OpenCodeIncompleteError as exc:
            self._check_attempt(attempt)
            if exc.upstream_code != "opencode_response_too_large":
                return result("history_incomplete")
            # The server cannot split a single native message. Never treat the
            # unread page as empty, and do not spin on this same response.
            gap = "history_oversized"
        else:
            layout = self._index._layouts.get(self._session_id)
            if (
                not isinstance(layout, LayoutCommit)
                or history.session_id != self._session_id
                or history.layout_revision != layout.revision
                or history.layout_messages != layout.observed_messages
            ):
                raise OpenCodeCalibrationChanged()
            self._layout = layout
            self._check_attempt(attempt)
            history_complete = history.read_complete
            representation = history.representation_complete
            if not history_complete:
                return result("history_incomplete")
            gap = None if representation else "history_partial"
        if frozen is None:
            failure = await read_notices()
            if failure is not None:
                return failure
        state = meta.state
        if (
            not isinstance(state, SessionState)
            or state.runtime != "opencode"
            or state.runtime_id != self._runtime_id
            or state.external_session_id != self._native_session_id
        ):
            raise OpenCodeCalibrationChanged()
        frozen_state = self._freeze_json(
            {
                "session_id": state.session_id,
                "external_session_id": state.external_session_id,
                "runtime": state.runtime,
                "runtime_id": state.runtime_id,
                "status": state.status,
                "status_reason": state.status_reason,
                "error": state.error,
                "selections": dict(state.selections),
                "metadata": {**state.metadata, **({"historyGap": gap} if gap else {})},
            },
            MAX_CACHED_STATE_BYTES,
        )
        if frozen_state is None:
            return result("state_snapshot_capacity")
        self._check_attempt(attempt)
        if gap:
            self._controls_ticket = attempt.ticket
        else:
            self._controls_ticket = None
            proof = self._window.seal_session(attempt.ticket)
            if proof is None:
                raise OpenCodeCalibrationChanged()
            self._proof = proof
        self.check_snapshot_attempt(attempt)
        self._snapshot = frozen
        self._state_snapshot = frozen_state
        return result(gap, controls_only=gap is not None)

    def state_snapshot(self) -> SessionState:
        """Detached state, authorized by the current original read only."""
        attempt = self._attempt
        if self._state_snapshot is None:
            raise NoticeSnapshotNotReady("Session state snapshot is not ready")
        failed = False
        try:
            self.check_snapshot_attempt(attempt)
            value = SessionState(**json.loads(self._state_snapshot))
            self.check_snapshot_attempt(attempt)
            return value
        except _KNOWN_ERRORS:
            self._discard(attempt)
            raise
        except Exception:  # noqa: BLE001 -- no local storage diagnostics
            failed = True
        if failed:
            self._discard(attempt)
            raise OpenCodeCalibrationChanged()

    def snapshot(self) -> dict:
        """Detached notice snapshot, bound to the same read as the state."""
        attempt = self._attempt
        if self._snapshot is None:
            raise NoticeSnapshotNotReady("Notice snapshot is not ready")
        failed = False
        try:
            self.check_snapshot_attempt(attempt)
            value = json.loads(self._snapshot)
            self.check_snapshot_attempt(attempt)
            return value
        except _KNOWN_ERRORS:
            self._discard(attempt)
            raise
        except Exception:  # noqa: BLE001 -- no local storage diagnostics
            failed = True
        if failed:
            self._discard(attempt)
            raise NoticeSnapshotNotReady("Notice snapshot is not ready")
