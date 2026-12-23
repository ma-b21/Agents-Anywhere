"""Single-session native reads -> strict receipts -> fenced digest checkpoints."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from dataclasses import dataclass
from typing import Any

from connector.runtime_protocol import RuntimeHostClient, SessionMeta, SessionState
from connector.runtime_protocol.errors import RuntimeUnavailableError
from connector.runtime_protocol.ingest_receipt import (
    IngestUnitReceipt,
    strict_ingest_request,
)
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.checkpoints import ProjectionCheckpointStore
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.control_store import digest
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


async def _verified_decline(client, identity, source, native, active, inbox, blocking):
    # A lack of /active alone cannot end another process's execution. Only
    # reconcile a locally acknowledged rejection against the exact last step.
    if active or inbox or blocking or not native.stamp.busy_outstanding:
        return False
    op = identity.controls.operation(
        source.generation, native.native_id, "decline-" + digest(native.stamp.busy)
    )
    if not op or op["kind"] != "interaction" or op["status"] != "accepted":
        return False
    result = await client.read_json(
        client._session_path(native.native_id, "/message"),
        params={"order": "desc", "limit": 1},
    )
    identity.assert_current(source)
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    item = rows[0]
    when = item.get("time")
    error = item.get("error")
    return (
        item.get("type") == "assistant"
        and item.get("sessionID", native.native_id) == native.native_id
        and isinstance(item.get("id"), str)
        and digest(item["id"]) == op["fingerprint"]
        and item.get("finish") == "error"
        and isinstance(error, dict)
        and error.get("type") == "aborted"
        and isinstance(when, dict)
        and type(when.get("created")) in (int, float)
        and type(when.get("completed")) in (int, float)
        and native.stamp.busy
        <= when["created"]
        <= when["completed"]
        <= native.stamp.updated
    )


def _is_agent_reminder(row: dict[str, Any]) -> bool:
    return row.get("type") == "synthetic" and row.get("delivery") == "steer"


def _pending_count(value: Any, native_id: str, *, prefix: str, limit: int) -> int:
    rows = _data(value, list)
    if len(rows) > limit:
        raise OpenCodeProtocolError()
    seen = set()
    reminders = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("sessionID") != native_id:
            raise OpenCodeProtocolError()
        row_id = _text(row.get("id"))
        if not row_id.startswith(prefix) or row_id in seen:
            raise OpenCodeProtocolError()
        seen.add(row_id)
        # Switching Plan/Build enqueues a synthetic steer for the *next*
        # prompt. It cannot run on its own. Still validate scope, uniqueness
        # and limits above, and keep real user steers blocking while queued.
        if prefix == "msg_" and _is_agent_reminder(row):
            reminders += 1
    return len(rows) - reminders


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

    Overall runtime calibration must pass its original ticket and shared
    publication_lock. Omitting them preserves standalone diagnostic behavior,
    not runtime-wide serialization. A guard requires an explicit original
    ticket. Lock order is session read -> publication -> identity anchor.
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
        publication_lock: asyncio.Lock | None = None,
    ) -> None:
        self._client = client
        self._host = host
        self._identity = identity
        self._source = source
        self._window = window
        self._runtime_id = _text(runtime_id, limit=128)
        if publication_lock is not None and not isinstance(
            publication_lock, asyncio.Lock
        ):
            raise TypeError(
                "OpenCode session publication requires a runtime-owned lock"
            )
        self._publication_lock = (
            publication_lock if publication_lock is not None else asyncio.Lock()
        )
        self._check_client()
        self._original_client = client
        self._original_endpoint = client.endpoint
        self._original_limits = client.limits
        self._original_host = host
        self._host_scope = self._host_binding()
        self._checkpoints = ProjectionCheckpointStore(host.runtime_kv, identity)
        self._lock = asyncio.Lock()

    def _check_client(self):
        if not isinstance(self._client, OpenCodeClient):
            raise TypeError("OpenCode session reads require the bounded native client")
        if (
            not isinstance(self._client.limits, OpenCodeClientLimits)
            or self._client.limits.max_json_bytes > 8 * 1024 * 1024
        ):
            raise ValueError("OpenCode session client exceeds the bounded read budget")

    def _host_binding(self):
        host = self._host
        if isinstance(host, RuntimeInstanceHost):
            if (
                host.instance.runtime_type != "opencode"
                or host.instance.runtime_id != self._runtime_id
            ):
                raise ValueError("OpenCode session requires its matching scoped Host")
            return (
                host.connector_id,
                host.instance.runtime_type,
                host.instance.runtime_id,
                host.source_key,
                host.session_namespace,
            )
        # Retain the pre-existing generic Host API for standalone diagnostics.
        # A future runtime owner must use a matching RuntimeInstanceHost.
        return (host.connector_id, None, None, None, host.session_namespace)

    def _check_scope(self) -> None:
        self._identity.assert_current(self._source)
        self._check_client()
        self._identity.assert_endpoint(self._source, self._client.endpoint.url)
        if (
            self._client is not self._original_client
            or self._client.endpoint is not self._original_endpoint
            or self._client.limits is not self._original_limits
            or self._client._closed
            or self._host is not self._original_host
            or self._host_binding() != self._host_scope
        ):
            raise OpenCodeCalibrationChanged()

    def _check(self, ticket: WindowTicket, native_id: str, guard=None) -> None:
        self._check_scope()
        if (
            not isinstance(ticket, WindowTicket)
            or ticket.session_id != native_id
            or not self._window.is_current(ticket)
        ):
            raise OpenCodeCalibrationChanged()
        if guard is not None:
            if not callable(guard):
                raise TypeError("OpenCode session requires a synchronous read guard")
            result = guard()
            if result is not None:
                if inspect.iscoroutine(result):
                    result.close()
                raise ValueError("OpenCode session requires a synchronous read guard")
            self._check(ticket, native_id)

    async def reconcile(
        self, native_id: str, *, ticket: WindowTicket | None = None, guard=None
    ) -> SessionReadResult:
        OpenCodeClient._session_path(native_id)
        if guard is not None and not callable(guard):
            raise TypeError("OpenCode session requires a synchronous read guard")
        if guard is not None and ticket is None:
            raise ValueError("OpenCode session guard requires its original read ticket")
        self._check_scope()
        if ticket is not None:
            self._check(ticket, native_id, guard)
        async with self._lock:
            self._check_scope()
            if ticket is None:
                ticket = self._window.begin_session(native_id)
            self._check(ticket, native_id, guard)
            native = parse_native_session(
                _data(await self._client.session_detail(native_id), dict),
                expected_id=native_id,
            )
            self._check(ticket, native_id, guard)
            self._identity.assert_anchor(self._source, native_id, native.stamp.created)
            active = _active(await self._client.active(), native_id)
            self._check(ticket, native_id, guard)
            inbox = _pending_count(
                await self._client.inbox(native_id),
                native_id,
                prefix="msg_",
                limit=100000,
            )
            self._check(ticket, native_id, guard)
            permissions = _pending_count(
                await self._client.pending_permissions(native_id),
                native_id,
                prefix="per",
                limit=512,
            )
            self._check(ticket, native_id, guard)
            forms = _pending_count(
                await self._client.pending_forms(native_id),
                native_id,
                prefix="frm_",
                limit=512,
            )
            self._check(ticket, native_id, guard)
            options = {
                "identity": self._identity,
                "source": self._source,
                "runtime_id": self._runtime_id,
            }
            meta = project_session_meta(native, **options)
            declined = await _verified_decline(
                self._client,
                self._identity,
                self._source,
                native,
                active,
                inbox,
                permissions or forms,
            )
            self._check(ticket, native_id, guard)
            state = project_session_state(
                native,
                ActivityObservation(
                    active, inbox, bool(permissions or forms), True, declined
                ),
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
            self._check(ticket, native_id, guard)
            async with self._publication_lock:
                return await self._publish(
                    native, meta, state, ticket, guard, frozen, digests
                )

    async def _publish(self, native, meta, state, ticket, guard, frozen, digests):
        native_id = native.native_id
        self._check(ticket, native_id, guard)
        attempt = self._checkpoints.prepare(self._source, meta.session_id, digests)
        self._check(ticket, native_id, guard)
        failed = False
        try:
            receipts = await self._host.publish_runtime_notifications_strict(
                "opencode", frozen, runtime_id=self._runtime_id
            )
        except Exception:  # noqa: BLE001
            failed = True
        self._check(ticket, native_id, guard)
        if failed:
            raise OpenCodeProjectionUnavailable()
        accepted = _accepted(receipts)  # Validate every row before any commit.
        if "meta" in accepted:
            await self._identity.record_anchor_after_ack(
                self._source, native_id, native.stamp.created
            )
            self._check(ticket, native_id, guard)
        if not self._checkpoints.acknowledge(self._source, attempt, accepted):
            raise OpenCodeCalibrationChanged()
        self._check(ticket, native_id, guard)
        return SessionReadResult(native, meta, state, ticket, accepted)
