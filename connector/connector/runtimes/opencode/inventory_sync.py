"""Bounded whole-directory reads and strict ACKs, not runtime/session readiness."""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import aclosing
from dataclasses import dataclass

from connector.runtime_protocol.errors import (
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
    RuntimeUpstreamError,
)
from connector.runtime_protocol.ingest_receipt import (
    IngestUnitReceipt,
    strict_ingest_request,
    validate_ingest_response,
)
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.errors import (
    OpenCodeIncompleteError,
    OpenCodeProtocolError,
)
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.sessions import (
    _text,
    parse_native_session,
    project_session_meta,
)
from connector.runtimes.opencode.window import LiveEventWindow, WindowTicket


class OpenCodeInventoryCapacity(RuntimeUnavailableError):
    code = "opencode_inventory_capacity"

    def __init__(self) -> None:
        super().__init__("OpenCode inventory exceeds its read or admission budget")


@dataclass(frozen=True, slots=True)
class InventoryLimits:
    page_size: int = 100
    max_pages: int = 1000
    max_sessions: int = 1024
    max_request_bytes: int = 512 * 1024

    def __post_init__(self) -> None:
        for value, ceiling in (
            (self.page_size, 100),
            (self.max_pages, 1000),
            (self.max_sessions, 1024),
            (self.max_request_bytes, 512 * 1024),
        ):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError("Invalid OpenCode inventory budget")


@dataclass(frozen=True, slots=True)
class InventoryReadResult:
    ticket: WindowTicket
    observed_sessions: int
    acknowledged_sessions: int
    complete_acknowledged: bool
    # Minimal directory references, never raw native rows or full metadata.
    references: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _Attempt:
    ticket: WindowTicket
    generation: int


def _encoded_size(value) -> int:
    return len(
        json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    )


class InventoryReconciler:
    """Caller-owned, fail-fast single scan; never starts tasks or retries.

    ALL inventory writers for this runtime must share inventory_lock across
    begin/read/complete/identity marker. publication_lock is shared with session
    publishers and held only for one strict request and its accepted anchors.
    Lock order: inventory -> publication -> identity. Neither complete accepted
    nor this result claims native transactionality or clears window dirty work.
    """

    def __init__(
        self,
        *,
        client: OpenCodeClient,
        host: RuntimeInstanceHost,
        identity: SourceIdentityStore,
        source: VerifiedSource,
        window: LiveEventWindow,
        runtime_id: str,
        inventory_lock: asyncio.Lock,
        publication_lock: asyncio.Lock,
        limits: InventoryLimits | None = None,
    ) -> None:
        if (
            not isinstance(inventory_lock, asyncio.Lock)
            or not isinstance(publication_lock, asyncio.Lock)
            or inventory_lock is publication_lock
        ):
            raise ValueError("OpenCode inventory requires distinct runtime-owned locks")
        if not isinstance(client, OpenCodeClient) or not isinstance(
            client.limits, OpenCodeClientLimits
        ):
            raise TypeError("OpenCode inventory requires the bounded native client")
        if client.limits.max_json_bytes > 8 * 1024 * 1024:
            raise ValueError("OpenCode inventory client exceeds the response budget")
        if not isinstance(host, RuntimeInstanceHost) or (
            host.instance.runtime_type != "opencode"
            or host.instance.runtime_id != runtime_id
            or host.runtime_kv is not identity._kv
        ):
            raise ValueError("OpenCode inventory requires its matching scoped Host")
        self._client, self._host = client, host
        self._identity, self._source, self._window = identity, source, window
        self._runtime_id = _text(runtime_id, limit=128)
        self._inventory_lock, self._publication_lock = inventory_lock, publication_lock
        self._limits = limits if limits is not None else InventoryLimits()
        if not isinstance(self._limits, InventoryLimits):
            raise TypeError("OpenCode inventory requires validated budgets")
        self._original = (
            client,
            host,
            identity,
            source,
            window,
            inventory_lock,
            publication_lock,
            self._limits,
        )
        self._endpoint, self._client_limits = client.endpoint, client.limits
        self._kv = host.runtime_kv
        self._scope = self._host_scope()
        self._loop = asyncio.get_running_loop()
        self._generation = 0
        self._attempt: _Attempt | None = None
        self._busy = False
        self._check_scope()

    def _host_scope(self):
        host = self._host
        return (
            host.connector_id,
            host.instance.runtime_type,
            host.instance.runtime_id,
            host.source_key,
            host.session_namespace,
        )

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise OpenCodeCalibrationChanged()

    def _check_scope(self) -> None:
        self._check_loop()
        current = (
            self._client,
            self._host,
            self._identity,
            self._source,
            self._window,
            self._inventory_lock,
            self._publication_lock,
            self._limits,
        )
        if any(a is not b for a, b in zip(current, self._original, strict=True)):
            raise OpenCodeCalibrationChanged()
        self._identity.assert_current(self._source)
        self._identity.assert_endpoint(self._source, self._client.endpoint.url)
        if (
            self._client.endpoint is not self._endpoint
            or self._client.limits is not self._client_limits
            or self._client._closed
            or self._host_scope() != self._scope
            or self._runtime_id != self._scope[2]
            or self._host.runtime_kv is not self._kv
            or self._identity._kv is not self._kv
        ):
            raise OpenCodeCalibrationChanged()

    def _check(self, attempt: _Attempt) -> None:
        self._check_scope()
        if (
            self._attempt is not attempt
            or self._generation != attempt.generation
            or not self._window.is_current(attempt.ticket)
        ):
            raise OpenCodeCalibrationChanged()

    def invalidate(self) -> None:
        # Lifecycle revocation is IO-free, including when source/storage failed.
        self._check_loop()
        self._generation += 1
        if self._attempt is not None:
            self._original[4].invalidate_inventory(self._attempt.ticket)

    def _freeze(self, notifications):
        # Measure before strict_ingest_request, so all legal capacity failures
        # use the same safe, typed error. No truncation or partial complete.
        if (
            _encoded_size({"notifications": notifications})
            > self._limits.max_request_bytes
        ):
            raise OpenCodeInventoryCapacity()
        return strict_ingest_request(notifications)["notifications"]

    async def _publish(self, attempt, notifications, native=None) -> None:
        self._check(attempt)
        frozen = self._freeze(notifications)
        async with self._publication_lock:
            self._check(attempt)
            failed = False
            try:
                receipts = await self._host.publish_runtime_notifications_strict(
                    "opencode", frozen, runtime_id=self._runtime_id
                )
            except Exception:  # noqa: BLE001 -- custom Host errors may contain secrets
                failed = True
            self._check(attempt)
            if failed:
                raise OpenCodeProjectionUnavailable()
            # Validate every receipt, even rejected rows, before persisting any
            # accepted facts. Reuse the strict wire validator for exact binding.
            invalid = False
            try:
                if not isinstance(receipts, tuple) or len(receipts) != len(frozen):
                    raise OpenCodeProtocolError()
                rejected = []
                for i, (receipt, item) in enumerate(zip(receipts, frozen, strict=True)):
                    if (
                        not isinstance(receipt, IngestUnitReceipt)
                        or type(receipt.index) is not int
                        or receipt.index != i
                        or receipt.method != item["method"]
                        or type(receipt.accepted) is not bool
                        or (receipt.accepted and receipt.rejection_code is not None)
                    ):
                        raise OpenCodeProtocolError()
                    if not receipt.accepted:
                        rejected.append(
                            {
                                "index": i,
                                "method": receipt.method,
                                "code": receipt.rejection_code,
                            }
                        )
                validate_ingest_response(
                    {"accepted": len(frozen) - len(rejected), "rejected": rejected},
                    frozen,
                )
            except Exception:  # noqa: BLE001 -- do not retain invalid receipt values
                invalid = True
            if invalid:
                raise OpenCodeProtocolError()
            if native is not None and receipts[0].accepted:
                await self._identity.record_anchor_after_ack(
                    self._source, native.native_id, native.stamp.created
                )
                self._check(attempt)
            if rejected:
                raise OpenCodeProjectionUnavailable()

    async def reconcile(self) -> InventoryReadResult:
        self._check_scope()
        if self._busy or self._inventory_lock.locked():
            raise OpenCodeInventoryCapacity()
        generation = self._generation
        self._busy = True
        attempt = None
        completed = False
        # Retain original lock/window for exception cleanup, never replacements.
        inventory_lock, window = self._inventory_lock, self._window
        failed = False
        try:
            async with inventory_lock:
                self._check_scope()
                if generation != self._generation:
                    raise OpenCodeCalibrationChanged()
                attempt = _Attempt(window.begin_inventory(), generation)
                self._attempt = attempt
                result = await self._scan(attempt)
                self._check(attempt)
                completed = True
                return result
        except (
            RuntimeUnavailableError,
            RuntimeUpstreamError,
            RuntimeInvalidRequestError,
        ):
            raise
        except Exception:  # noqa: BLE001 -- unexpected native/local failures are private
            failed = True
        finally:
            if not completed and attempt is not None:
                window.invalidate_inventory(attempt.ticket)
            if not completed and self._attempt is attempt:
                self._attempt = None
            self._busy = False
        if failed:
            raise OpenCodeProjectionUnavailable()

    async def _scan(self, attempt) -> InventoryReadResult:
        scope = {"runtime": "opencode", "runtimeId": self._runtime_id}
        token = secrets.token_hex(32)
        await self._publish(
            attempt,
            [
                {
                    "method": "session.inventory.begin",
                    "params": {**scope, "scanToken": token},
                }
            ],
        )
        complete = {
            "method": "session.inventory.complete",
            "params": {**scope, "scanToken": token, "complete": True, "sessions": []},
        }
        entries = complete["params"]["sessions"]
        complete_bytes = _encoded_size({"notifications": [complete]})
        seen_native, seen_aa = set(), set()
        references = []
        pages_seen = acknowledged = 0
        terminal = False
        async with aclosing(
            self._client.iter_session_pages(limit=self._limits.page_size, cursor=None)
        ) as pages:
            async for page in pages:
                self._check(attempt)
                pages_seen += 1
                if (
                    pages_seen > self._limits.max_pages
                    or len(page["data"]) > self._limits.page_size
                ):
                    raise OpenCodeInventoryCapacity()
                for row in page["data"]:
                    self._check(attempt)
                    if len(entries) >= self._limits.max_sessions:
                        raise OpenCodeInventoryCapacity()
                    native = parse_native_session(row)
                    OpenCodeClient._session_path(native.native_id)
                    self._identity.assert_anchor(
                        self._source, native.native_id, native.stamp.created
                    )
                    meta = project_session_meta(
                        native,
                        identity=self._identity,
                        source=self._source,
                        runtime_id=self._runtime_id,
                    )
                    if native.native_id in seen_native or meta.session_id in seen_aa:
                        raise OpenCodeProtocolError()
                    entry = {
                        "sessionId": meta.session_id,
                        "externalSessionId": native.native_id,
                        "sourceState": meta.source_state.availability,
                    }
                    complete_bytes += _encoded_size(entry) + bool(entries)
                    if complete_bytes > self._limits.max_request_bytes:
                        raise OpenCodeInventoryCapacity()
                    entries.append(entry)
                    seen_native.add(native.native_id)
                    seen_aa.add(meta.session_id)
                    common = {
                        **scope,
                        "sessionId": meta.session_id,
                        "externalSessionId": native.native_id,
                    }
                    await self._publish(
                        attempt,
                        [
                            {
                                "method": "session.meta.upsert",
                                "params": {
                                    **common,
                                    "title": meta.title,
                                    "cwd": meta.cwd,
                                    "lastActivityAt": meta.ordering_time,
                                    "metadata": dict(meta.metadata),
                                },
                            },
                            {
                                "method": "session.source.updated",
                                "params": {
                                    **common,
                                    "availability": meta.source_state.availability,
                                    "observationOrigin": "inventory",
                                },
                            },
                        ],
                        native,
                    )
                    acknowledged += 1
                    references.append(
                        (native.native_id, meta.session_id, native.revision)
                    )
                    await asyncio.sleep(0)
                    self._check(attempt)
                terminal = page["cursor"].get("next") is None
                if not terminal and pages_seen >= self._limits.max_pages:
                    raise OpenCodeInventoryCapacity()
                # Do not retain a previous native page during the next read.
                row = native = meta = None
                page = None
            self._check(attempt)
        self._check(attempt)
        if not terminal:
            raise OpenCodeIncompleteError()
        await self._publish(attempt, [complete])
        self._check(attempt)
        await self._identity.record_inventory_acked(
            self._source, guard=lambda: self._check(attempt)
        )
        self._check(attempt)
        return InventoryReadResult(
            attempt.ticket, len(entries), acknowledged, True, tuple(references)
        )
