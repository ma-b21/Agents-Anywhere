"""Bounded explicit session calibration: single flight, no retry scheduler."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass

from connector.runtime_protocol.errors import RuntimeUnavailableError
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.notice_storage import BudgetedNoticeStore
from connector.runtimes.opencode.session_calibration import (
    _KNOWN_ERRORS,
    SessionCalibrationOwner,
)
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.sessions import _text


class OpenCodeCalibrationCapacity(RuntimeUnavailableError):
    code = "opencode_calibration_capacity"

    def __init__(self):
        super().__init__("OpenCode calibration is at bounded capacity; retry later")


@dataclass(frozen=True, slots=True)
class CalibrationPoolLimits:
    max_owners: int = 4
    max_waiters: int = 32
    snapshot_bytes: int = 256 * 1024

    def __post_init__(self):
        for value, ceiling in (
            (self.max_owners, 4),
            (self.max_waiters, 32),
            (self.snapshot_bytes, 256 * 1024),
        ):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError("Invalid OpenCode calibration pool budget")


@dataclass(slots=True)
class _Entry:
    owner: SessionCalibrationOwner
    task: asyncio.Task | None = None
    kind: str | None = None
    revoked: bool = False


class CalibrationPool:
    """One pool per runtime; borrowed dependencies are never closed or rebound.

    All calls, including the leader, consume one of max_waiters while awaiting.
    A worker with zero waiters still finishes one attempt; exceptions are always
    observed. Cancelled-but-not-done workers retain their entry and key ownership.
    Only explicit calls schedule work, and no queue, timers or retries exist.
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
        runtime_id,
        history_lock,
        publication_lock,
        limits=None,
        on_message=None,
        on_notice_ready=None,
        recent_history=None,
        interactions_enabled=False,
    ):
        if (
            not isinstance(history_lock, asyncio.Lock)
            or not isinstance(publication_lock, asyncio.Lock)
            or history_lock is publication_lock
        ):
            raise ValueError("OpenCode calibration pool requires distinct owned locks")
        self.limits = limits or CalibrationPoolLimits()
        if not isinstance(self.limits, CalibrationPoolLimits):
            raise TypeError("Invalid OpenCode calibration pool limits")
        if (
            not isinstance(client, OpenCodeClient)
            or not isinstance(client.limits, OpenCodeClientLimits)
            or client.limits.max_json_bytes > 8 * 1024 * 1024
        ):
            raise ValueError("OpenCode calibration pool requires its bounded client")
        self._client, self._index, self._host = client, index, host
        self._identity, self._source, self._window = identity, source, window
        self._runtime_id = _text(runtime_id, limit=128)
        self._originals = (client, index, host, identity, source, window)
        self._endpoint, self._client_limits = client.endpoint, client.limits
        self._host_scope = self._host_binding()
        self._loop = asyncio.get_running_loop()
        self._history_lock, self._publication_lock = history_lock, publication_lock
        self._original_locks = history_lock, publication_lock
        self._original_limits = self.limits
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._waiters = 0
        self._closed = False
        self._accepting = True
        self._generation = 0
        self._cleanup_task = None
        self._on_message = on_message
        self._on_notice_ready = on_notice_ready
        self._recent_history = recent_history
        self._interactions_enabled = interactions_enabled
        self._notice_store = BudgetedNoticeStore(host.runtime_kv, identity, source)
        self._check_scope()

    @property
    def owner_count(self):
        return len(self._entries)

    @property
    def worker_count(self):
        # Retiring/cancelled workers count until their task has actually ended.
        return sum(
            entry.task is not None and not entry.task.done()
            for entry in self._entries.values()
        )

    @property
    def waiter_count(self):
        return self._waiters

    def _host_binding(self):
        host = self._host
        if (
            not isinstance(host, RuntimeInstanceHost)
            or host.instance.runtime_type != "opencode"
            or host.instance.runtime_id != self._runtime_id
        ):
            raise ValueError(
                "OpenCode calibration pool requires its matching scoped Host"
            )
        return (
            host.connector_id,
            host.instance.runtime_type,
            host.instance.runtime_id,
            host.source_key,
            host.session_namespace,
        )

    def _check_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise ValueError("OpenCode calibration pool belongs to its runtime loop")

    def _check_scope(self):
        self._check_loop()
        if any(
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
        ):
            raise OpenCodeCalibrationChanged()
        if (
            self._history_lock is not self._original_locks[0]
            or self._publication_lock is not self._original_locks[1]
            or self.limits is not self._original_limits
        ):
            raise OpenCodeCalibrationChanged()
        self._identity.assert_current(self._source)
        self._identity.assert_endpoint(self._source, self._client.endpoint.url)
        self._index._check(self._source)
        if (
            self._index._identity is not self._identity
            or self._client.endpoint is not self._endpoint
            or self._client.limits is not self._client_limits
            or self._client._closed
            or self._host_binding() != self._host_scope
        ):
            raise OpenCodeCalibrationChanged()
        self._notice_store.assert_binding(
            self._host.runtime_kv, self._identity, self._source
        )
        self._notice_store.check()

    def _require_admission(self):
        if self._closed or not self._accepting or self._cleanup_task is not None:
            raise OpenCodeCalibrationChanged()
        self._check_scope()

    def _done(self, native_id, entry, task):
        _observe(task)
        if self._entries.get(native_id) is entry and entry.task is task:
            entry.task = None
            entry.kind = None
            if entry.revoked:
                self._entries.pop(native_id)

    def _owner(self, native_id):
        entry = self._entries.get(native_id)
        if entry is not None:
            # A done task may be awaiting its callback; reap it before admission.
            if entry.task is not None and entry.task.done():
                self._done(native_id, entry, entry.task)
                entry = self._entries.get(native_id)
            if entry is not None:
                if entry.revoked:
                    raise OpenCodeCalibrationChanged()
                self._entries.move_to_end(native_id)
                return entry
        if len(self._entries) >= self.limits.max_owners:
            # The scheduler may already have reaped a completed task, one
            # event-loop turn before its done callback clears this slot.
            for key, item in tuple(self._entries.items()):
                if item.task is not None and item.task.done():
                    self._done(key, item, item.task)
        if len(self._entries) >= self.limits.max_owners:
            victim = next(
                (key for key, item in self._entries.items() if item.task is None), None
            )
            if victim is None:
                raise OpenCodeCalibrationCapacity()
            old = self._entries.pop(victim)
            old.owner.release_cache()
        owner = SessionCalibrationOwner(
            client=self._client,
            index=self._index,
            host=self._host,
            identity=self._identity,
            source=self._source,
            window=self._window,
            native_session_id=native_id,
            runtime_id=self._runtime_id,
            session_lock=asyncio.Lock(),
            history_lock=self._history_lock,
            publication_lock=self._publication_lock,
            snapshot_bytes=self.limits.snapshot_bytes,
            notice_store=self._notice_store,
            on_notice_ready=self._on_notice_ready,
            interactions_enabled=self._interactions_enabled,
        )
        entry = _Entry(owner)
        owner._history._publisher.on_message = self._on_message
        owner._history.recent = self._recent_history
        self._entries[native_id] = entry
        return entry

    async def _run(self, native_id, entry, generation):
        # An eager task factory may enter native/Host callbacks synchronously.
        # Register the original task/kind before any callback can reenter submit.
        await asyncio.sleep(0)
        completed = failed = False
        try:
            self._require_admission()
            if (
                generation != self._generation
                or self._entries.get(native_id) is not entry
                or entry.revoked
            ):
                raise OpenCodeCalibrationChanged()
            result = await entry.owner.reconcile()
            self._require_admission()
            if (
                generation != self._generation
                or self._entries.get(native_id) is not entry
                or entry.revoked
            ):
                raise OpenCodeCalibrationChanged()
            completed = result.has_snapshots
            return result, entry.owner._attempt
        except _KNOWN_ERRORS:
            raise
        except Exception:  # noqa: BLE001 -- never leak arbitrary local/Host errors
            failed = True
        finally:
            if not completed:
                entry.owner.invalidate()
        if failed:
            raise OpenCodeProjectionUnavailable()

    async def _run_state(self, native_id, entry, generation):
        # Same registration barrier as full workers: no orphan/reentrant task.
        await asyncio.sleep(0)
        failed = False
        try:
            self._require_admission()
            if (
                generation != self._generation
                or self._entries.get(native_id) is not entry
                or entry.revoked
            ):
                raise OpenCodeCalibrationChanged()
            await entry.owner.publish_state()
            self._require_admission()
            if (
                generation != self._generation
                or self._entries.get(native_id) is not entry
                or entry.revoked
            ):
                raise OpenCodeCalibrationChanged()
            # No state-only value can become RPC authority or a full result.
            return
        except _KNOWN_ERRORS:
            raise
        except Exception:  # noqa: BLE001 -- never leak arbitrary local/Host errors
            failed = True
        if failed:
            raise OpenCodeProjectionUnavailable()

    def submit(self, native_id) -> asyncio.Task:
        """Admit/join one original full worker without a waiter or wrapper task.

        The returned task retains the full worker's (result, original_attempt)
        shape. Consumers must recheck scope/proof before exposing ready results;
        reconcile() performs that check for callers that need an awaited result.
        A state-only worker is not a full single flight: retry after capacity.
        """
        OpenCodeClient._session_path(native_id)
        self._require_admission()
        entry = self._owner(native_id)
        task = entry.task
        if task is not None:
            if entry.kind != "full":
                raise OpenCodeCalibrationCapacity()
            return task
        task = asyncio.create_task(self._run(native_id, entry, self._generation))
        entry.task, entry.kind = task, "full"
        task.add_done_callback(lambda done: self._done(native_id, entry, done))
        return task

    def submit_state(self, native_id, *, force=False) -> asyncio.Task | None:
        """Best-effort state publication; busy/cache-ready means skip, not wait."""
        OpenCodeClient._session_path(native_id)
        self._require_admission()
        entry = self._owner(native_id)
        if entry.task is not None:
            return None
        if not force:
            try:
                entry.owner.state_snapshot()
            except (NoticeSnapshotNotReady, OpenCodeCalibrationChanged):
                pass
            else:
                return None
        task = asyncio.create_task(self._run_state(native_id, entry, self._generation))
        entry.task, entry.kind = task, "state"
        task.add_done_callback(lambda done: self._done(native_id, entry, done))
        return task

    async def reconcile(self, native_id):
        OpenCodeClient._session_path(native_id)
        self._require_admission()
        if self._waiters >= self.limits.max_waiters:
            raise OpenCodeCalibrationCapacity()
        self._waiters += 1
        try:
            generation = self._generation
            task = self.submit(native_id)
            entry = self._entries[native_id]
            result, attempt = await asyncio.shield(task)
            self._require_admission()
            if (
                generation != self._generation
                or self._entries.get(native_id) is not entry
                or entry.revoked
            ):
                raise OpenCodeCalibrationChanged()
            if result.has_snapshots:
                # A worker can finish before a waiting caller resumes. A revoke,
                # newer attempt or lifecycle change in that gap revokes ready.
                # A registered successor may still be at its eager-start barrier
                # and have not replaced the owner's proof yet.
                if entry.task is not None and entry.task is not task:
                    raise OpenCodeCalibrationChanged()
                entry.owner.check_snapshot_attempt(attempt)
            return result
        finally:
            # Old-generation waiters are still counted until their own finally;
            # reset never zeros this shared counter or touches their allowance.
            self._waiters -= 1

    def snapshot(self, native_id):
        OpenCodeClient._session_path(native_id)
        self._require_admission()
        entry = self._entries.get(native_id)
        if entry is None or entry.revoked:
            raise NoticeSnapshotNotReady("Notice snapshot is not ready")
        value = entry.owner.snapshot()
        self._entries.move_to_end(native_id)
        return value

    def state_snapshot(self, native_id):
        OpenCodeClient._session_path(native_id)
        self._require_admission()
        entry = self._entries.get(native_id)
        if entry is None or entry.revoked:
            raise NoticeSnapshotNotReady("Session state snapshot is not ready")
        value = entry.owner.state_snapshot()
        self._entries.move_to_end(native_id)
        return value

    def revoke(self, native_id):
        """IO-free; retiring task retains its slot/key until its done callback."""
        self._check_loop()
        OpenCodeClient._session_path(native_id)
        entry = self._entries.get(native_id)
        if entry is None:
            return
        entry.revoked = True
        entry.owner.invalidate()
        if entry.task is None:
            self._entries.pop(native_id)
        elif not entry.task.done():
            _cancel(entry.task)
        else:
            self._done(native_id, entry, entry.task)

    def _begin_cleanup(self, *, close):
        self._check_loop()
        if close:
            self._closed = True
        if self._cleanup_task is not None:
            return self._cleanup_task
        if not close and self._closed:
            raise OpenCodeCalibrationChanged()
        self._accepting = False
        self._generation += 1
        tasks = []
        for entry in self._entries.values():
            entry.revoked = True
            entry.owner.invalidate()
            if entry.task is not None:
                tasks.append(entry.task)
                _cancel(entry.task)
        task = asyncio.create_task(self._drain(tasks))
        self._cleanup_task = task
        task.add_done_callback(_observe)
        return task

    async def _drain(self, tasks):
        # Register ownership before even an empty drain can finish under an
        # eager task factory. Otherwise its completed task could be reinstalled
        # after it already cleared _cleanup_task, permanently blocking admission.
        await asyncio.sleep(0)
        await asyncio.gather(*tasks, return_exceptions=True)
        self._entries.clear()
        if self._recent_history is not None:
            self._recent_history.clear()
        self._cleanup_task = None
        self._accepting = not self._closed

    async def reset(self):
        """Reopen only after all owned work drains, with the original dependencies."""
        await asyncio.shield(self._begin_cleanup(close=False))

    async def close(self):
        """Permanent admission stop; caller cancellation cannot disown cleanup."""
        await asyncio.shield(self._begin_cleanup(close=True))


def _observe(task):
    if not task.cancelled():
        task.exception()


def _cancel(task):
    # Repeated revoke/reset must not inject a second cancellation into the
    # worker's cleanup. Ownership remains until actual completion, not cancel().
    if not task.done() and not task.cancelling():
        task.cancel()
