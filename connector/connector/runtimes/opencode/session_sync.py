"""Single-session native reads -> strict receipts -> fenced digest checkpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from connector.runtime_protocol import RuntimeHostClient, SessionMeta, SessionState
from connector.runtime_protocol.errors import RuntimeUnavailableError
from connector.runtime_protocol.ingest_receipt import (
    IngestUnitReceipt,
    strict_ingest_request,
)
from connector.runtimes.opencode.checkpoints import ProjectionCheckpointStore
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource
from connector.runtimes.opencode.sessions import (
    NativeSession,
    _text,
    parse_native_session,
    project_session_meta,
)
from connector.runtimes.opencode.state import ActivityObservation, project_session_state
from connector.runtimes.opencode.window import LiveEventWindow, WindowTicket

_UNITS = ("meta", "source", "state")
_METHODS = ("session.meta.upsert", "session.source.updated", "session.state.updated")


class OpenCodeCalibrationChanged(RuntimeUnavailableError):
    code = "opencode_calibration_changed"

    def __init__(self) -> None:
        super().__init__("OpenCode changed during read calibration; reconcile again")


class OpenCodeProjectionUnavailable(RuntimeUnavailableError):
    code = "opencode_projection_unavailable"

    def __init__(self) -> None:
        super().__init__(
            "OpenCode projection was not acknowledged; reconcile before retrying"
        )


@dataclass(frozen=True, slots=True)
class SessionReadResult:
    native: NativeSession
    meta: SessionMeta
    state: SessionState
    ticket: WindowTicket
    acknowledged: frozenset[str]

    @property
    def projections_acknowledged(self) -> bool:
        # Only meta/source/state. NOT timeline/notices or whole-session readiness.
        return self.acknowledged == frozenset(_UNITS)


def _data(value: Any, kind: type) -> Any:
    if (
        not isinstance(value, dict)
        or value.keys() != {"data"}
        or not isinstance(value["data"], kind)
    ):
        raise OpenCodeProtocolError()
    return value["data"]


def _active(value: Any, native_id: str) -> bool:
    rows = _data(value, dict)
    if len(rows) > 100000:
        raise OpenCodeProtocolError()
    for session_id, state in rows.items():
        if not _text(session_id).startswith("ses") or state != {"type": "running"}:
            raise OpenCodeProtocolError()
    return native_id in rows


def _pending_count(value: Any, native_id: str, *, prefix: str, limit: int) -> int:
    rows = _data(value, list)
    if len(rows) > limit:
        raise OpenCodeProtocolError()
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("sessionID") != native_id:
            raise OpenCodeProtocolError()
        row_id = _text(row.get("id"))
        if not row_id.startswith(prefix) or row_id in seen:
            raise OpenCodeProtocolError()
        seen.add(row_id)
    return len(rows)


def _notifications(meta: SessionMeta, state: SessionState) -> list[dict[str, Any]]:
    scope = {
        "runtime": "opencode",
        "runtimeId": meta.runtime_id,
        "sessionId": meta.session_id,
        "externalSessionId": meta.external_session_id,
    }
    return [
        {
            "method": _METHODS[0],
            "params": {
                **scope,
                "title": meta.title,
                "cwd": meta.cwd,
                "lastActivityAt": meta.ordering_time,
                "metadata": dict(meta.metadata),
            },
        },
        {
            "method": _METHODS[1],
            "params": {
                **scope,
                "availability": meta.source_state.availability,
                "observationOrigin": "inventory",
            },
        },
        {
            "method": _METHODS[2],
            "params": {
                **scope,
                "status": state.status,
                "statusReason": state.status_reason,
                "error": dict(state.error) if state.error is not None else None,
                "selections": dict(state.selections),
                "metadata": dict(state.metadata),
            },
        },
    ]


def _accepted(receipts: Any) -> frozenset[str]:
    if not isinstance(receipts, tuple) or len(receipts) != len(_UNITS):
        raise OpenCodeProtocolError()
    accepted = set()
    for i, receipt in enumerate(receipts):
        if (
            not isinstance(receipt, IngestUnitReceipt)
            or type(receipt.index) is not int
            or receipt.index != i
            or receipt.method != _METHODS[i]
            or type(receipt.accepted) is not bool
            or (receipt.accepted and receipt.rejection_code is not None)
            or (
                not receipt.accepted
                and (
                    not isinstance(receipt.rejection_code, str)
                    or not 1 <= len(receipt.rejection_code) <= 128
                    or not receipt.rejection_code.isascii()
                    or any(
                        not (c.isalnum() or c in "_.-") for c in receipt.rejection_code
                    )
                )
            )
        ):
            raise OpenCodeProtocolError()
        if receipt.accepted:
            accepted.add(_UNITS[i])
    return frozenset(accepted)


class SessionReconciler:
    """One runtime-owned instance. Serializes reads/publication, not a scheduler.

    Does not clear the window session ticket: timeline and reliable notice ACKs
    still have to join this result. Caller owns subscription, retry/backoff and
    the number of tasks waiting for this object's lock.
    """

    def __init__(
        self,
        *,
        client: OpenCodeClient,
        host: RuntimeHostClient,
        identity: SourceIdentityStore,
        source: VerifiedSource,
        window: LiveEventWindow,
        runtime_id: str,
    ) -> None:
        self._client = client
        self._host = host
        self._identity = identity
        self._source = source
        self._window = window
        self._runtime_id = _text(runtime_id, limit=128)
        self._checkpoints = ProjectionCheckpointStore(host.runtime_kv, identity)
        self._lock = asyncio.Lock()

    def _check(self, ticket: WindowTicket) -> None:
        self._identity.assert_current(self._source)
        if not self._window.is_current(ticket):
            raise OpenCodeCalibrationChanged()

    async def reconcile(self, native_id: str) -> SessionReadResult:
        async with self._lock:
            self._identity.assert_current(self._source)
            ticket = self._window.begin_session(native_id)
            native = parse_native_session(
                _data(await self._client.session_detail(native_id), dict),
                expected_id=native_id,
            )
            self._check(ticket)
            self._identity.assert_anchor(self._source, native_id, native.stamp.created)
            active = _active(await self._client.active(), native_id)
            self._check(ticket)
            inbox = _pending_count(
                await self._client.inbox(native_id),
                native_id,
                prefix="msg_",
                limit=100000,
            )
            self._check(ticket)
            permissions = _pending_count(
                await self._client.pending_permissions(native_id),
                native_id,
                prefix="per",
                limit=512,
            )
            self._check(ticket)
            forms = _pending_count(
                await self._client.pending_forms(native_id),
                native_id,
                prefix="frm_",
                limit=512,
            )
            self._check(ticket)
            options = {
                "identity": self._identity,
                "source": self._source,
                "runtime_id": self._runtime_id,
            }
            meta = project_session_meta(native, **options)
            state = project_session_state(
                native,
                ActivityObservation(active, inbox, bool(permissions or forms), True),
                **options,
            )
            frozen = strict_ingest_request(_notifications(meta, state))["notifications"]
            digests = {
                key: hashlib.sha256(
                    json.dumps(
                        item, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                    ).encode()
                ).hexdigest()
                for key, item in zip(_UNITS, frozen, strict=True)
            }
            self._check(ticket)
            attempt = self._checkpoints.prepare(self._source, meta.session_id, digests)
            self._check(ticket)
            failed = False
            try:
                receipts = await self._host.publish_runtime_notifications_strict(
                    "opencode", frozen, runtime_id=self._runtime_id
                )
            except Exception:  # noqa: BLE001
                failed = True
            if failed:
                raise OpenCodeProjectionUnavailable()
            self._check(ticket)
            accepted = _accepted(receipts)  # Validate every row before any commit.
            if "meta" in accepted:
                await self._identity.record_anchor_after_ack(
                    self._source, native_id, native.stamp.created
                )
                self._check(ticket)
            if not self._checkpoints.acknowledge(self._source, attempt, accepted):
                raise OpenCodeCalibrationChanged()
            self._check(ticket)
            return SessionReadResult(native, meta, state, ticket, accepted)
