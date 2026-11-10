"""Lease-scoped, ordered notice publication; guards contain no notice content.

Redis guard CAS and PUBLISH share one fenced transaction. Without Redis the
whole operation uses the shared coordinator's session lock in one process.
Missing/expired guards never admit data. Only an explicit admission can create
a new random lease, which MUST be followed by native reconciliation.
"""

from __future__ import annotations

import copy
import json
import secrets
import time
from typing import Any

from pydantic import ValidationError
from redis.exceptions import WatchError

from agent_server.core.models import NoticeIn
from agent_server.core.notice_delivery import (
    SETTLED_STATUSES,
    NoticeDeliveryItem,
    NoticeDeliveryRequest,
    NoticeDeliveryResponse,
    NoticeDeliveryResult,
    canonical_json,
    delivery_digest,
)
from agent_server.core.notice_snapshot_contract import validate_notice_snapshot
from agent_server.infra.redis_coordinator import RedisCoordinator
from agent_server.infra.timeline_broker import TimelineBroker


class NoticeDeliveryError(Exception):
    pass


class NoticeDeliveryService:
    def __init__(
        self,
        coordinator: RedisCoordinator,
        broker: TimelineBroker,
        *,
        ttl_seconds: int = 3600,
        max_scopes: int = 1024,
        max_notices: int = 1024,
    ) -> None:
        self._coordinator = coordinator
        self._broker = broker
        self._ttl = ttl_seconds
        self._max_scopes = max_scopes
        self._max_notices = max_notices
        self._local: dict[str, tuple[float, dict[str, Any]]] = {}

    async def validate_snapshot(
        self, store: Any, connector_id: str, snapshot: dict[str, Any]
    ) -> None:
        """Read-only lease/ACK check. Never admit/reset, renew TTL or flush writes."""
        validate_notice_snapshot(snapshot)
        item = NoticeDeliveryItem(
            **snapshot["scope"], deliveryId="snapshot-read", operation="admit"
        )
        await self._binding(store, connector_id, item)
        lock_name = f"session-revision:{item.sessionId}"
        async with self._coordinator.lock(lock_name):
            await self._binding(store, connector_id, item)
            key = self._key(connector_id, item)
            if not self._coordinator.distributed:
                epoch = await self._coordinator.server_epoch()
                guard = await self._load(key)
                self._validate_snapshot_guard(snapshot, guard, epoch)
                return
            try:
                lock_key, token = self._coordinator.lock_fence(lock_name)
                async with self._coordinator.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(lock_key, key)
                    current_token = await pipe.get(lock_key)
                    if isinstance(current_token, bytes):
                        current_token = current_token.decode("utf-8")
                    if current_token != token:
                        raise NoticeDeliveryError("snapshot_stale")
                    raw = await pipe.get(key)
                    guard = json.loads(raw) if raw is not None else None
                    epoch = await self._coordinator.server_epoch(client=pipe)
                    self._validate_snapshot_guard(snapshot, guard, epoch)
                    # Read-only EXEC verifies WATCH without modifying guard/TTL.
                    pipe.multi()
                    pipe.ping()
                    await pipe.execute()
            except WatchError:
                raise NoticeDeliveryError("snapshot_stale") from None

    @staticmethod
    def _validate_snapshot_guard(
        snapshot: dict[str, Any], guard: dict[str, Any] | None, epoch: str
    ) -> None:
        if (
            guard is None
            or guard["serverEpoch"] != epoch
            or guard["leaseId"] != snapshot["leaseId"]
            or guard["sourceNamespace"] != snapshot["scope"]["sourceNamespace"]
        ):
            raise NoticeDeliveryError("snapshot_stale")
        facts = {fact["noticeId"]: fact for fact in snapshot["watermarks"]}
        for notice_id, previous in guard["notices"].items():
            fact = facts.get(notice_id)
            if (
                fact is None
                or fact["revision"] != previous["revision"]
                or fact["settled"] != previous["settled"]
            ):
                raise NoticeDeliveryError("snapshot_stale")
        for notice in snapshot["notices"]:
            previous = guard["notices"].get(notice["noticeId"])
            if (
                previous is None
                or previous["settled"]
                or previous["revision"] != notice["revision"]
                or previous["digest"] != delivery_digest(notice)
            ):
                raise NoticeDeliveryError("snapshot_not_acknowledged")

    async def deliver(
        self, store: Any, connector_id: str, payload: NoticeDeliveryRequest
    ) -> NoticeDeliveryResponse:
        results = []
        for index, item in enumerate(payload.items):
            result = NoticeDeliveryResult(
                index=index,
                deliveryId=item.deliveryId,
                requestDigest=delivery_digest(item.wire()),
                outcome="rejected",
            )
            # Exceptions such as Redis/broker failures deliberately abort the HTTP
            # response: the complete batch is unknown and safe to retry.
            try:
                await self._binding(store, connector_id, item)
                async with store.session_revision_fence(item.sessionId):
                    await self._binding(store, connector_id, item)
                    await self._deliver_one(store, connector_id, item, result)
            except NoticeDeliveryError as exc:
                result.code = str(exc)
            results.append(result)
        return NoticeDeliveryResponse(results=results)

    async def _binding(
        self, store: Any, connector_id: str, item: NoticeDeliveryItem
    ) -> None:
        try:
            session = await store.get_session(item.sessionId)
        except KeyError as exc:
            raise NoticeDeliveryError("session_not_found") from exc
        if (session.connectorId, session.runtime, session.runtimeId) != (
            connector_id,
            "opencode",
            item.runtimeId,
        ):
            raise NoticeDeliveryError("session_binding_mismatch")
        if item.runtimeId in await store.get_unconfigured_runtime_ids(connector_id):
            raise NoticeDeliveryError("runtime_not_configured")

    def _key(self, connector_id: str, item: NoticeDeliveryItem) -> str:
        # A session has exactly one live source. Namespaces do not create
        # parallel valid leases capable of overwriting each other's notices.
        scope = delivery_digest([connector_id, item.runtimeId, item.sessionId])
        return self._coordinator.key("notice-delivery", scope)

    async def _load(self, key: str) -> dict[str, Any] | None:
        if self._coordinator.distributed:
            raw = await self._coordinator.client.get(key)
            return json.loads(raw) if raw is not None else None
        now = time.monotonic()
        for expired in [
            key for key, (deadline, _) in self._local.items() if deadline <= now
        ]:
            del self._local[expired]
        entry = self._local.get(key)
        return copy.deepcopy(entry[1]) if entry is not None else None

    async def _deliver_one(
        self,
        store: Any,
        connector_id: str,
        item: NoticeDeliveryItem,
        result: NoticeDeliveryResult,
    ) -> None:
        key = self._key(connector_id, item)
        lock_name = f"session-revision:{item.sessionId}"
        # Share the same fence as timeline/state, including in no-Redis mode.
        if not self._coordinator.holds_lock(lock_name):
            async with self._coordinator.lock(lock_name):
                return await self._apply(store, item, result, key, lock_name)
        await self._apply(store, item, result, key, lock_name)

    async def _apply(
        self,
        store: Any,
        item: NoticeDeliveryItem,
        result: NoticeDeliveryResult,
        key: str,
        lock_name: str,
    ) -> None:
        old = await self._load(key)
        epoch = await self._coordinator.server_epoch()
        valid_epoch = old is not None and old.get("serverEpoch") == epoch
        if valid_epoch and old["sourceNamespace"] != item.sourceNamespace:
            raise NoticeDeliveryError("source_conflict")
        if item.operation == "admit":
            if not valid_epoch:
                if (
                    not self._coordinator.distributed
                    and len(self._local) >= self._max_scopes
                ):
                    raise NoticeDeliveryError("capacity_exceeded")
                new = {
                    "leaseId": secrets.token_hex(32),
                    "sourceNamespace": item.sourceNamespace,
                    "serverEpoch": epoch,
                    "notices": {},
                }
                await self._commit(key, old, new, lock_name, item.sessionId)
            else:
                new = old
            result.outcome, result.leaseId = "admitted", new["leaseId"]
            return
        if not valid_epoch or old["leaseId"] != item.leaseId:
            raise NoticeDeliveryError("reconcile_required")
        if item.operation == "reset":
            new = {
                "leaseId": secrets.token_hex(32),
                "sourceNamespace": item.sourceNamespace,
                "serverEpoch": epoch,
                "notices": {},
            }
            await self._commit(key, old, new, lock_name, item.sessionId)
            result.outcome, result.leaseId = "admitted", new["leaseId"]
            return
        notice = self._notice(item)
        settled = notice.status in SETTLED_STATUSES
        notice_digest = delivery_digest(item.notice)
        previous = old["notices"].get(notice.noticeId)
        if previous is not None:
            if (
                notice.revision == previous["revision"]
                and notice_digest != previous["digest"]
            ):
                raise NoticeDeliveryError("version_conflict")
            if notice.revision < previous["revision"] or (
                previous["settled"] and not settled
            ):
                result.outcome, result.leaseId = "superseded", item.leaseId
                return
        elif len(old["notices"]) >= self._max_notices:
            # Invalidate the entire lease. Never evict individual tombstones.
            await self._commit(key, old, None, lock_name, item.sessionId)
            raise NoticeDeliveryError("capacity_exceeded")
        new = copy.deepcopy(old)
        new["notices"][notice.noticeId] = {
            "revision": notice.revision,
            "digest": notice_digest,
            "settled": settled,
        }
        notice.metadata = {
            **notice.metadata,
            "noticeDelivery": {
                "version": 1,
                "sourceNamespace": item.sourceNamespace,
                "leaseId": item.leaseId,
                "revision": notice.revision,
                "settled": settled,
            },
        }
        next_seq = max(1, await store.get_session_seq(item.sessionId))
        envelope = {
            "sessionId": item.sessionId,
            "nextSeq": next_seq,
            "items": [],
            "notices": [notice.model_dump(mode="json", by_alias=True)],
        }
        await self._commit(key, old, new, lock_name, item.sessionId, envelope)
        result.outcome = (
            "duplicate"
            if previous is not None and notice.revision == previous["revision"]
            else "published"
        )
        result.leaseId = item.leaseId

    @staticmethod
    def _notice(item: NoticeDeliveryItem) -> NoticeIn:
        raw = item.notice or {}
        revision = raw.get("revision")
        if type(revision) is not int or not 1 <= revision <= 2**53 - 1:
            raise NoticeDeliveryError("invalid_notice")
        if (
            not isinstance(raw.get("noticeId"), str)
            or not 1 <= len(raw["noticeId"]) <= 256
        ):
            raise NoticeDeliveryError("invalid_notice")
        if (
            raw.get("sessionId") != item.sessionId
            or not isinstance(raw.get("source"), dict)
            or raw["source"].get("runtime") != "opencode"
        ):
            raise NoticeDeliveryError("notice_binding_mismatch")
        try:
            notice = NoticeIn.model_validate(raw)
        except ValidationError as exc:
            raise NoticeDeliveryError("invalid_notice") from exc
        if notice.status in SETTLED_STATUSES and (
            notice.actions or notice.responseRequired or notice.blocking is not None
        ):
            raise NoticeDeliveryError("invalid_settled_notice")
        return notice

    async def _commit(
        self,
        key: str,
        old: dict[str, Any] | None,
        new: dict[str, Any] | None,
        lock_name: str,
        session_id: str,
        envelope: dict[str, Any] | None = None,
    ) -> None:
        if self._coordinator.distributed:
            # WATCH the document as well as the owner token. Expiration,
            # eviction or reset between validation and EXEC must not resurrect
            # an old lease. No Redis failure falls back to process-local state.
            try:
                lock_key, token = self._coordinator.lock_fence(lock_name)
                async with self._coordinator.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(lock_key, key)
                    current_token = await pipe.get(lock_key)
                    if isinstance(current_token, bytes):
                        current_token = current_token.decode("utf-8")
                    if current_token != token:
                        raise RuntimeError("notice delivery lock lost")
                    raw = await pipe.get(key)
                    current = json.loads(raw) if raw is not None else None
                    if current != old:
                        raise NoticeDeliveryError("reconcile_required")
                    # The epoch read must share the WATCH connection. A read
                    # before WATCH misses restart + old-AOF restoration before
                    # the next connection establishes its observation.
                    epoch = await self._coordinator.server_epoch(client=pipe)
                    expected = new if new is not None else old
                    if expected is not None and expected["serverEpoch"] != epoch:
                        raise NoticeDeliveryError("reconcile_required")
                    pipe.multi()
                    if new is None:
                        pipe.delete(key)
                    else:
                        pipe.set(key, canonical_json(new), ex=self._ttl)
                    if envelope is not None:
                        pipe.publish(
                            self._coordinator.channel("timeline", session_id),
                            canonical_json(envelope),
                        )
                    await pipe.execute()
            except WatchError as exc:
                raise NoticeDeliveryError("reconcile_required") from exc
            return
        # No suspension between final deadline check and mutation/publication
        # except the broker itself, while the per-session lock remains held.
        if await self._load(key) != old:
            raise NoticeDeliveryError("reconcile_required")
        if new is None:
            self._local.pop(key, None)
        else:
            self._local[key] = (time.monotonic() + self._ttl, new)
        # Retain the watermark even if publication raises/cancels. An equal
        # retry always republishes; no success receipt exists until it does.
        # A process crash loses this lease and old data is then inadmissible.
        if envelope is not None:
            await self._broker.publish(session_id, envelope)
