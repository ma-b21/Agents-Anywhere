"""Bounded read-only REST/SSE synchronization and provisional live publication."""

from __future__ import annotations

import asyncio
from collections import OrderedDict

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtimes.opencode.calibration_pool import CalibrationPool
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.discovery import probe_service
from connector.runtimes.opencode.errors import OpenCodeHTTPError
from connector.runtimes.opencode.history_sync import OpenCodeTailChanged, RecentHistory
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.inventory_sync import InventoryReconciler
from connector.runtimes.opencode.live_stream import LiveStream
from connector.runtimes.opencode.live_subscription import LiveEventSubscriber
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.runtimes.opencode.sessions import parse_native_session
from connector.runtimes.opencode.timeline_index import TimelineIndex
from connector.runtimes.opencode.window import LiveEventWindow


def _observe(task):
    if not task.cancelled():
        task.exception()


def _cancel(task):
    if task is not None and not task.done() and not task.cancelling():
        task.cancel()


class ReadOnlySync:
    """Two resident loops, one inventory worker, at most four pool workers.

    Callbacks only coalesce bounded work and wake. No per-event task or full
    history read for unopened inventory sessions. Verified ephemeral fragments
    preserve durable REST proofs. Witnessed live prefixes use existing slots
    and a separate provisional marker; canonical content comes only from REST.
    The runtime owns and eventually closes the borrowed native client.
    """

    def __init__(
        self, *, client, host, identity, source, runtime_id, interactions_enabled=False
    ):
        self.on_catalog_change = None
        self._loop = asyncio.get_running_loop()
        if not isinstance(host, RuntimeInstanceHost):
            raise TypeError("OpenCode read wiring requires its scoped Host")
        self._client, self._host = client, host
        self._identity, self._source = identity, source
        self._runtime_id = runtime_id
        self._target = identity._verified_target
        self._window = LiveEventWindow()
        self._publication_lock = asyncio.Lock()
        self._live = LiveStream()
        self._live_at = 0.0
        self._index = TimelineIndex(
            host.runtime_kv,
            identity,
            host.runtime_kv.path.parent / "opencode-timeline.sqlite",
        )
        self._index.initialize(source)
        self._pool = CalibrationPool(
            client=client,
            index=self._index,
            host=host,
            identity=identity,
            source=source,
            window=self._window,
            runtime_id=runtime_id,
            history_lock=asyncio.Lock(),
            publication_lock=self._publication_lock,
            on_message=self._live.observed,
            on_notice_ready=self._signal_readers,
            recent_history=RecentHistory(self._live),
            interactions_enabled=interactions_enabled,
        )
        self._inventory = InventoryReconciler(
            client=client,
            host=host,
            identity=identity,
            source=source,
            window=self._window,
            runtime_id=runtime_id,
            inventory_lock=asyncio.Lock(),
            publication_lock=self._publication_lock,
        )
        self._subscriber = LiveEventSubscriber(
            client=client,
            identity=identity,
            source=source,
            window=self._window,
            subscription_lock=asyncio.Lock(),
            notify=self._notify,
        )
        self._originals = (
            client,
            host,
            identity,
            source,
            self._window,
            self._index,
            self._pool,
            self._inventory,
            self._subscriber,
            self._publication_lock,
        )
        self._kv = host.runtime_kv
        self._scope = self._host_scope()
        self._wake = asyncio.Event()
        self._state_changed = asyncio.Event()
        self._state_waiters = 0
        self._tasks = ()
        self._cleanup_task = None
        self._scan_task = None
        self._scan_version = 0
        self._scan_retry_at = 0.0
        self._inflight = {}
        self._known = {}
        self._revisions = {}
        self._watched = OrderedDict()
        self._interactive = set()
        self._resend = set()
        self._full_pending = OrderedDict()
        self._state_pending = OrderedDict()
        self._changed_states = OrderedDict()
        self._priority_burst = 0
        self._version = 0
        self._inventory_version = 0
        self._inventory_needed = True
        self._reset_version = 0
        self._reset_needed = False
        self._handshake = False
        self._closed = False
        self._terminal = False
        self._epoch = self._window.epoch
        self._next_kind = "full"
        self._retry_at = 0.0
        self._failures = 0
        self._retry_min, self._retry_max = 1.0, 30.0
        self._compensation_interval = 30.0
        self._compensation_at = self._loop.time() + self._compensation_interval
        self._check()

    def _host_scope(self):
        host = self._host
        return (
            host.connector_id,
            host.instance.runtime_type,
            host.instance.runtime_id,
            host.source_key,
            host.session_namespace,
        )

    def _check_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise OpenCodeCalibrationChanged()

    def _check(self):
        self._check_loop()
        if (
            self._closed
            or self._terminal
            or any(
                current is not original
                for current, original in zip(
                    (
                        self._client,
                        self._host,
                        self._identity,
                        self._source,
                        self._window,
                        self._index,
                        self._pool,
                        self._inventory,
                        self._subscriber,
                        self._publication_lock,
                    ),
                    self._originals,
                    strict=True,
                )
            )
        ):
            raise OpenCodeCalibrationChanged()
        self._identity.assert_current(self._source)
        if (
            self._identity._verified_target is not self._target
            or self._host_scope() != self._scope
            or self._host.runtime_kv is not self._kv
        ):
            raise OpenCodeCalibrationChanged()
        self._pool._check_scope()
        self._inventory._check_scope()
        self._subscriber._check()

    def start(self):
        self._check()
        if self._tasks:
            return
        self._tasks = (
            asyncio.create_task(self._subscribe()),
            asyncio.create_task(self._recover()),
        )
        for task in self._tasks:
            task.add_done_callback(_observe)

    def _dirty_inventory(self):
        self._inventory_needed = True
        self._inventory_version += 1

    def _queue_all(self):
        self._changed_states.clear()
        # ONLY accepted inventory IDs enter the state queue (at most 1024).
        self._state_pending = OrderedDict(
            (native, self._version) for native in self._revisions
        )
        for native in self._watched:
            self._full_pending[native] = self._version

    def _notify(self, kind, native_id=None):
        self._check_loop()
        if self._closed or self._terminal:
            return
        try:
            self._check()
        except (SourceIdentityError, OpenCodeCalibrationChanged):
            self._quarantine()
            return
        if kind == "ephemeral" and self._epoch == self._window.epoch:
            # The subscriber uses only actual, bounded window admissions. These
            # Four native types do not project durable REST changes. Only
            # already-watched sessions feed bounded provisional prefixes;
            # deltas create no new demands, native reads or per-event tasks.
            while (admitted := self._window.pop()) is not None:
                if admitted.session_id in self._watched:
                    self._live.consume(admitted.decode())
            self._wake.set()
            return
        self._version += 1
        if kind == "closed" and self.on_catalog_change is not None:
            self.on_catalog_change()
        epoch_changed = self._epoch != self._window.epoch
        # A scoped event for an inventoried session already schedules a
        # fresh meta/source/state publication. Only a new/global hint, epoch
        # change or interrupted scan requires another directory walk.
        if (
            epoch_changed
            or kind in {"connected", "closed"}
            or native_id not in self._revisions
            or self._scan_task is not None
        ):
            self._dirty_inventory()
        self._epoch = self._window.epoch
        if kind in {"connected", "closed"}:
            self._handshake = kind == "connected"
            self._signal_readers()
        if kind in {"connected", "closed"} or epoch_changed:
            self._live.reset()
            self._reset_version += 1
            self._reset_needed = True
            self._queue_all()
        elif native_id is None:
            self._queue_all()
        else:
            # Unknown hints request inventory, never arbitrary detail/history.
            if native_id in self._revisions:
                self._state_pending[native_id] = self._version
                # A fresh event must not wait behind a periodic walk of every
                # sidebar session. Keys are a subset of the current inventory.
                self._changed_states[native_id] = None
            if native_id in self._watched:
                self._full_pending[native_id] = self._version
                if native_id in self._revisions and (
                    self._inventory_needed or self._scan_task is not None
                ):
                    # A durable change to an already opened, inventoried
                    # session should not wait for a new directory walk.
                    self._interactive.add(native_id)
        # append() already fenced durable changes. Witnessed starts/ends also
        # update the bounded live lifecycle, then release admitted payloads.
        while (admitted := self._window.pop()) is not None:
            if admitted.session_id in self._watched:
                self._live.consume(admitted.decode())
            elif admitted.session_id is None:
                if self.on_catalog_change and admitted.decode()["type"].startswith(
                    (
                        "config.",
                        "project.",
                        "provider.",
                        "agent.",
                        "model.",
                        "server.instance.",
                    )
                ):
                    self.on_catalog_change()
                self._live.reset()
        self._wake.set()

    def resolve(self, session_id, native_id):
        self._check()
        if native_id is None:
            native_id = self._identity.controls.native_for(
                self._source.generation, session_id
            )
            if native_id is None:
                native_id = self._known.get(session_id)
            if native_id is None:
                self._dirty_inventory()
                self._wake.set()
                raise NoticeSnapshotNotReady("OpenCode session mapping is not ready")
        OpenCodeClient._session_path(native_id)
        if self._identity.session_id(self._source, native_id) != session_id:
            raise RuntimeInvalidRequestError(
                "OpenCode session does not match its native binding"
            )
        return native_id

    def request(self, native_id=None, *, resend=False):
        self._check()
        if native_id is None:
            self._version += 1
            self._window.require_runtime_reconcile()
            self._live.reset()
            self._epoch = self._window.epoch
            self._inventory.invalidate()
            self._reset_version += 1
            self._reset_needed = True
            self._dirty_inventory()
            self._queue_all()
        else:
            OpenCodeClient._session_path(native_id)
            self._watched[native_id] = None
            self._watched.move_to_end(native_id)
            if len(self._watched) > 32:
                old, _ = self._watched.popitem(last=False)
                self._live.reset(old)
                self._interactive.discard(old)
                self._resend.discard(old)
                self._full_pending.pop(old, None)
            # Recovery demands queued before the event handshake should
            # first obtain a verified directory, just like automatic retries.
            # A timer may already have queued this session. Promote that
            # demand without restarting work already publishing its history.
            running = self._inflight.get(native_id)
            if self._handshake and (not running or running[2] != "full" or resend):
                self._interactive.add(native_id)
            if resend and native_id not in self._resend:
                # Explicit Server resync may mean lost remote data. Replay the
                # session even when another read is already using cached ACKs.
                self._version += 1
                self._resend.add(native_id)
                self._full_pending[native_id] = self._version
            # Polling misses coalesce the same demand, not a new dirty version.
            self._full_pending.setdefault(native_id, self._version)
        self._wake.set()

    def state(self, native_id):
        self._check()
        try:
            return self._pool.state_snapshot(native_id)
        except (NoticeSnapshotNotReady, OpenCodeCalibrationChanged):
            self._check()  # Cache/proof miss only; never swallow scope failure.
            self.request(native_id)
            return None

    async def rpc_state(self, native_id, *, timeout=4.0, observe=None):
        """Join short reads, then use native activity without waiting for history.

        A direct observation never seals a notice snapshot or marks history
        complete. The control performs its own identity and revision checks.
        """
        cached = self.state(native_id)
        if cached is not None or self._state_waiters >= 32:
            return cached
        self._state_waiters += 1
        self._full_pending.move_to_end(native_id, last=False)
        epoch = self._window.epoch
        deadline = self._loop.time() + timeout
        try:
            try:
                async with asyncio.timeout(min(timeout, 0.2) if observe else timeout):
                    while self._handshake and self._window.connected:
                        changed = self._state_changed
                        await changed.wait()
                        self._check()
                        try:
                            return self._pool.state_snapshot(native_id)
                        except (NoticeSnapshotNotReady, OpenCodeCalibrationChanged):
                            self._check()
                            if native_id not in self._full_pending:
                                return None
            except TimeoutError:
                if observe is None or not self._handshake or not self._window.connected:
                    return None
                self._check()
                if epoch != self._window.epoch:
                    return None
                try:
                    async with asyncio.timeout_at(deadline):
                        _, state = await observe(native_id)
                except TimeoutError:
                    return None
                self._check()
                if (
                    self._handshake
                    and self._window.connected
                    and epoch == self._window.epoch
                ):
                    return state
        finally:
            self._state_waiters -= 1
        return None

    def _signal_readers(self):
        if self._state_waiters:
            self._state_changed.set()
            self._state_changed = asyncio.Event()

    def snapshot(self, native_id):
        self._check()
        try:
            return self._pool.snapshot(native_id)
        except (NoticeSnapshotNotReady, OpenCodeCalibrationChanged):
            self._check()
            self.request(native_id)
        raise NoticeSnapshotNotReady("OpenCode notice snapshot is not ready")

    async def rpc_snapshot(self, native_id, *, timeout=0.5):
        """Join an in-flight native notice ACK, without waiting for full history.

        A fast state read can report a question just before its notice is
        acknowledged. A signal is only a hint: always revalidate the owner's
        ticket. Never turn an unavailable snapshot into an empty notice set.
        """
        try:
            return self.snapshot(native_id)
        except NoticeSnapshotNotReady:
            if (
                not self._handshake
                or not self._window.connected
                or self._state_waiters >= 32
            ):
                raise
        epoch = self._window.epoch
        self._state_waiters += 1
        try:
            async with asyncio.timeout(timeout):
                while (
                    self._handshake
                    and self._window.connected
                    and native_id in self._full_pending
                ):
                    await self._state_changed.wait()
                    self._check()
                    if (
                        not self._handshake
                        or not self._window.connected
                        or epoch != self._window.epoch
                    ):
                        break
                    try:
                        return self._pool.snapshot(native_id)
                    except (NoticeSnapshotNotReady, OpenCodeCalibrationChanged):
                        self._check()
        except TimeoutError:
            pass
        finally:
            self._state_waiters -= 1
        raise NoticeSnapshotNotReady("OpenCode notice snapshot is not ready")

    def _backoff(self):
        self._failures = min(self._failures + 1, 10)
        self._retry_at = max(
            self._retry_at,
            self._loop.time()
            + min(self._retry_max, self._retry_min * 2 ** (self._failures - 1)),
        )

    async def _verify_reconnect(self):
        """Do not blindly trust the old endpoint after an SSE disconnect.

        Reuse only the same process/version and at least one matching accepted
        anchor if any imported facts exist. Ambiguous empty sources require a
        fresh explicit attach/continuity confirmation, not silent rebinding.
        """
        self._check()
        probe = await probe_service(self._client)
        self._check()
        target = self._target.connection_generation
        if not probe.compatible or (probe.pid, probe.version) != (target[1], target[3]):
            raise SourceIdentityError()
        anchors = tuple(dict(row) for row in self._identity._state["anchors"])
        if not anchors:
            if self._identity._state["inventoryAcked"]:
                raise SourceIdentityError()
            return
        matched = False
        for anchor in anchors:
            # 404 may mean a deleted anchor, not continuity. Other HTTP errors
            # are transient and do not convert to an empty native inventory.
            missing = False
            try:
                response = await self._client.session_detail(anchor["id"])
            except OpenCodeHTTPError as exc:
                if exc.status_code != 404:
                    raise
                missing = True
            self._check()
            if missing:
                continue
            if not isinstance(response, dict) or response.keys() != {"data"}:
                raise SourceIdentityError()
            observed = parse_native_session(response["data"], expected_id=anchor["id"])
            if observed.stamp.created != anchor["created"]:
                raise SourceIdentityError()
            matched = True
        if not matched:
            raise SourceIdentityError()

    def _quarantine(self):
        self._terminal = True
        self._signal_readers()
        # An old bundle must not fence a subsequently attached source.
        identity, source, window = self._originals[2:5]
        if identity._verified is source:
            identity.fence()
        window.require_runtime_reconcile()
        self._originals[7].invalidate()
        self._wake.set()

    async def _subscribe(self):
        await asyncio.sleep(0)  # Ownership registration under eager factories.
        delay = self._retry_min
        first = True
        while not self._closed and not self._terminal:
            try:
                self._check()
                if not first:
                    await self._verify_reconnect()
                first = False
                await self._subscriber.run()
            except (SourceIdentityError, OpenCodeCalibrationChanged):
                self._quarantine()
                return
            except Exception:  # noqa: BLE001, S110 -- never log source/transport secrets
                pass
            if not self._closed and not self._terminal:
                await asyncio.sleep(delay)
                delay = min(self._retry_max, delay * 2)

    def _watch_task(self, task):
        def done(completed):
            _observe(completed)
            self._wake.set()

        task.add_done_callback(done)

    def _reap(self):
        self._check()
        failed = False
        completed = False
        task = self._scan_task
        if task is not None and task.done():
            completed = True
            self._scan_task = None
            newer_scan = self._scan_version != self._inventory_version
            if task.cancelled() or task.exception() is not None:
                if (
                    not task.cancelled()
                    and isinstance(task.exception(), OpenCodeCalibrationChanged)
                    and newer_scan
                ):
                    # An SSE event interrupted the directory walk. Cool down
                    # that walk only; known sessions still need fresh states.
                    self._scan_retry_at = self._loop.time() + self._retry_min
                else:
                    failed = True
            else:
                result, version = task.result()
                if not self._window.is_current(result.ticket):
                    if newer_scan:
                        self._scan_retry_at = self._loop.time() + self._retry_min
                    else:
                        failed = True
                else:
                    self._known = {aa: native for native, aa, _ in result.references}
                    revisions = {
                        native: revision for native, _, revision in result.references
                    }
                    self._state_pending = OrderedDict(
                        (native, value)
                        for native, value in self._state_pending.items()
                        if native in revisions
                    )
                    for native, revision in revisions.items():
                        if self._revisions.get(native) != revision:
                            self._state_pending[native] = self._version
                    self._changed_states = OrderedDict(
                        (native, None)
                        for native in self._changed_states
                        if native in self._state_pending
                    )
                    self._revisions = revisions
                    if self._inventory_version == version:
                        self._inventory_needed = False
        for native, (task, version, kind) in tuple(self._inflight.items()):
            if not task.done():
                continue
            completed = True
            self._inflight.pop(native)
            pending = self._full_pending if kind == "full" else self._state_pending
            error = None if task.cancelled() else task.exception()
            ready = not task.cancelled() and error is None
            if ready and kind == "full":
                result, attempt = task.result()
                ready = result.has_snapshots
                if ready:
                    entry = self._pool._entries.get(native)
                    if entry is None or (
                        entry.task is not None and entry.task is not task
                    ):
                        ready = False
                    else:
                        try:
                            entry.owner.check_snapshot_attempt(attempt)
                        except OpenCodeCalibrationChanged as exc:
                            error = exc
                            ready = False
            if ready:
                if pending.get(native) == version:
                    pending.pop(native)
                if (
                    kind == "full"
                    and self._state_pending.get(native, version + 1) <= version
                ):
                    self._state_pending.pop(native)
            elif isinstance(error, OpenCodeTailChanged):
                # A separate process appended during a slow history pass.
                # Reopen alongside a slow directory scan, with the same binding.
                if native in pending:
                    self._interactive.add(native)
                    pending.move_to_end(native)
            elif (
                isinstance(error, OpenCodeCalibrationChanged)
                and pending.get(native, version) > version
                and native in self._changed_states
            ):
                # A newer event revoked this original ticket while reading.
                # The current request is already queued and needs fresh state.
                continue
            elif isinstance(error, OpenCodeHTTPError) and error.status_code == 404:
                # Missing sessions retry only after a new event/read, never
                # monopolize every admission cycle forever.
                if pending.get(native) == version:
                    pending.pop(native)
                self._dirty_inventory()
                failed = True
            else:
                if native in pending:
                    pending.move_to_end(native)
                failed = True
        if completed:
            self._signal_readers()
        if failed:
            self._backoff()
        elif completed:
            self._failures = 0
        return completed

    async def _scan(self, version):
        await asyncio.sleep(0)
        result = await self._inventory.reconcile()
        return result, version

    def _compensate(self):
        """Bounded missed-event recovery, without reconnecting/cancelling work.

        Unopened sessions read metadata/state only. Only the existing watched
        LRU may reread history. Coalesce with pending/in-flight demands instead
        of making slow reads perpetually stale on every timer tick.
        """
        self._compensation_at = self._loop.time() + self._compensation_interval
        # A remote Connector can take longer than one tick to ACK a directory
        # walk. A timer is not a new event: never supersede that scan's version.
        if not self._inventory_needed and self._scan_task is None:
            self._dirty_inventory()
        for native in self._revisions:
            self._state_pending.setdefault(native, self._version)
        for native in self._watched:
            self._full_pending.setdefault(native, self._version)
        # A long directory scan may overlap every retry after a disconnect.
        # Let one previously inventoried, watched session resume per tick.
        # Existing explicit opens stay first; submit rotates the pending FIFO.
        if not self._interactive:
            for native in self._full_pending:
                running = self._inflight.get(native)
                if (
                    native in self._watched
                    and native in self._revisions
                    and (running is None or running[2] != "full")
                ):
                    self._interactive.add(native)
                    break

    async def _reset(self, *, terminal=False):
        version = self._reset_version
        self._originals[7].invalidate()
        _cancel(self._scan_task)
        if self._scan_task is not None:
            await asyncio.gather(self._scan_task, return_exceptions=True)
            self._scan_task = None
        if terminal:
            await self._originals[6].close()
        else:
            await self._originals[6].reset()
        self._inflight.clear()
        if version == self._reset_version:
            self._reset_needed = False

    def _schedule(self):
        if (
            self._inventory_needed
            and self._scan_task is None
            and self._loop.time() >= self._scan_retry_at
        ):
            self._scan_version = self._inventory_version
            self._scan_task = asyncio.create_task(self._scan(self._scan_version))
            self._watch_task(self._scan_task)
        attempts = 0
        while len(self._inflight) < 4 and attempts < 8:
            # Alternate full/state classes. Rotate failures so no four broken
            # sessions can starve the remaining sessions or sidebar updates.
            kind = self._next_kind
            # Staging is serialized, but a worker doing its second pass has
            # released the index. Give explicit opens priority over a long
            # sidebar queue, leaving at least one slot for state updates.
            full_count = sum(work[2] == "full" for work in self._inflight.values())
            interactive = {
                n: v
                for n, v in self._full_pending.items()
                if n in self._interactive and n not in self._inflight
            }
            if interactive and full_count < 3:
                kind = "full"
            elif full_count:
                kind = "state"
            # Explicit opens and fresh changes to watched sessions have verified
            # native bindings. They may run alongside the walk. Other retries wait
            # for a stable scan so a broken session cannot starve inventory.
            scanning = self._inventory_needed or self._scan_task is not None
            full = interactive if scanning or interactive else self._full_pending
            queues = {
                "full": full if full_count < 3 else {},
                "state": self._state_pending,
            }
            candidate = next(
                (native for native in queues[kind] if native not in self._inflight),
                None,
            )
            if candidate is None:
                kind = "state" if kind == "full" else "full"
                candidate = next(
                    (native for native in queues[kind] if native not in self._inflight),
                    None,
                )
            if candidate is None:
                return
            if kind == "state":
                # One FIFO admission in eight guarantees background progress
                # under a sustained stream of events on a few hot sessions.
                changed = next(
                    (n for n in self._changed_states if n not in self._inflight),
                    None,
                )
                if changed is not None and self._priority_burst < 7:
                    candidate = changed
                    self._priority_burst += 1
                else:
                    self._priority_burst = 0
            self._next_kind = "state" if kind == "full" else "full"
            pending = self._full_pending if kind == "full" else self._state_pending
            version = pending[candidate]
            pending.move_to_end(candidate)
            if candidate in self._changed_states:
                self._changed_states.move_to_end(candidate)
            attempts += 1
            try:
                task = (
                    self._pool.submit(candidate)
                    if kind == "full"
                    else self._pool.submit_state(candidate, force=True)
                )
                if kind == "full":
                    self._interactive.discard(candidate)
                if self._state_pending.get(candidate, version) <= version:
                    self._changed_states.pop(candidate, None)
                if kind == "full" and candidate in self._resend:
                    # submit() registers the task before its first read.
                    self._pool._recent_history.forget_session(
                        self._identity.session_id(self._source, candidate)
                    )
                    self._resend.remove(candidate)
                if task is None:
                    self._pool.state_snapshot(candidate)
                    pending.pop(candidate)
                else:
                    self._inflight[candidate] = (task, version, kind)
                    self._watch_task(task)
            except Exception:  # noqa: BLE001 -- even admission errors cool down
                self._check()
                self._backoff()
                return

    async def _recover(self):
        await asyncio.sleep(0)
        while not self._closed:
            self._wake.clear()
            try:
                if self._terminal:
                    _cancel(self._tasks[0])
                    await self._reset(terminal=True)
                    return
                self._check()
                if self._reap() and self._state_waiters:
                    # Let notified readers consume the sealed proof before a
                    # queued fifth session can evict it from the four-slot pool.
                    await asyncio.sleep(0)
                    if self._closed or self._terminal:
                        continue
                    self._check()
                if self._reset_needed:
                    await self._reset()
                    # A newer reset may have arrived while old work drained.
                    continue
                if self._handshake and self._window.connected:
                    if self._loop.time() >= self._compensation_at:
                        self._compensate()
                    remaining = self._retry_at - self._loop.time()
                    if remaining <= 0:
                        self._schedule()
                        if self._loop.time() >= self._live_at:
                            self._live_at = self._loop.time() + 0.1
                            await self._live.flush(self)
            except (SourceIdentityError, OpenCodeCalibrationChanged):
                self._quarantine()
                continue
            except Exception:  # noqa: BLE001 -- deterministic errors must cool down too
                self._backoff()
            if self._closed:
                return
            pending = (
                self._inventory_needed or self._full_pending or self._state_pending
            )
            if self._handshake and self._window.connected:
                # One owned coroutine/timer. Failed admission retries without
                # external wake; event storms cannot bypass the cooldown.
                timeout = max(0.001, self._compensation_at - self._loop.time())
                if self._live.ready(self):
                    timeout = min(
                        timeout,
                        max(
                            0.001,
                            max(self._live_at, self._retry_at) - self._loop.time(),
                        ),
                    )
                if pending:
                    timeout = min(
                        timeout,
                        max(self._retry_min, self._retry_at - self._loop.time()),
                    )
                try:
                    async with asyncio.timeout(timeout):
                        await self._wake.wait()
                except TimeoutError:
                    pass
            else:
                await self._wake.wait()

    async def close(self):
        self._check_loop()
        if self._cleanup_task is None:
            self._closed = True
            self._signal_readers()
            self._originals[4].require_runtime_reconcile()
            self._originals[7].invalidate()
            for task in (*self._tasks, self._scan_task):
                _cancel(task)
            self._cleanup_task = asyncio.create_task(self._drain())
            self._cleanup_task.add_done_callback(_observe)
        await asyncio.shield(self._cleanup_task)

    async def _drain(self):
        await asyncio.sleep(0)  # Register ownership even under eager task factories.
        tasks = [task for task in (*self._tasks, self._scan_task) if task is not None]
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._originals[6].close()
        self._inflight.clear()
        self._known.clear()
        self._revisions.clear()
        self._full_pending.clear()
        self._state_pending.clear()
        self._changed_states.clear()
        self._watched.clear()
        self._interactive.clear()
        self._resend.clear()
        self._live.reset()
