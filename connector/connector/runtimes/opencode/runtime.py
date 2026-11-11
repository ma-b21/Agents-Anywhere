from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from connector.runtime_protocol import (
    AgentRuntime,
    RuntimeCapabilitySet,
    RuntimeConfig,
    RuntimeHostClient,
    RuntimeIdentity,
    RuntimeUnavailableError,
    SessionState,
)
from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.notice_outbox import NoticeSnapshotNotReady
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.discovery import (
    OpenCodeDiscoveryError,
    probe_service,
    read_registration,
)
from connector.runtimes.opencode.endpoint import (
    OpenCodeEndpoint,
    endpoint_from_environment,
)
from connector.runtimes.opencode.errors import OpenCodeHTTPError, OpenCodeProtocolError
from connector.runtimes.opencode.identity import (
    SourceIdentityStore,
    SourceTarget,
    VerifiedSource,
)
from connector.runtimes.opencode.provider_config import logical_source
from connector.runtimes.opencode.read_sync import ReadOnlySync


class OpenCodeRuntime(AgentRuntime):
    def __init__(
        self,
        *,
        config: RuntimeConfig,
        host: RuntimeHostClient,
        client_factory: Callable[[OpenCodeEndpoint], OpenCodeClient] = OpenCodeClient,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config
        self._host = host
        self._client_factory = client_factory
        self._environment = environment
        self._client: OpenCodeClient | None = None
        self._sync: ReadOnlySync | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._verified: VerifiedSource | None = None
        self._service_version: str | None = None
        self._identity_store = SourceIdentityStore(
            host.runtime_kv, owner=f"{host.connector_id}/{config.runtime_id}"
        )
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_epoch = 0
        self._loop = asyncio.get_running_loop()

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeUnavailableError(
                "OpenCode runtime belongs to its original loop"
            )

    @property
    def sync_mode(self) -> str:
        return "events"

    @property
    def identity(self) -> RuntimeIdentity:
        return RuntimeIdentity(
            runtime="opencode",
            runtime_version=self._service_version,
            display_name="OpenCode",
            runtime_id=self._config.runtime_id,
        )

    async def get_config(self) -> RuntimeConfig:
        return self._config

    async def get_runtime_capabilities(self) -> RuntimeCapabilitySet:
        return RuntimeCapabilitySet(
            runtime="opencode",
            revision=1,
            capabilities=(),
            metadata={
                "readOnly": True,
                "synchronizationReady": self._sync is not None
                and not self._sync._terminal
                and not self._sync._closed,
            },
        )

    async def start(self) -> None:
        self._check_loop()
        epoch = self._lifecycle_epoch
        async with self._lifecycle_lock:
            if epoch != self._lifecycle_epoch:
                raise RuntimeUnavailableError("OpenCode attach was stopped")
            if self._close_task is not None:
                await asyncio.shield(self._close_task)
            if self._verified is not None:
                self._identity_store.assert_current(self._verified)
                return
            values = self._config.values
            registration = None
            if values["connectionMode"] == "discovery":
                registration = await asyncio.to_thread(
                    read_registration, Path(str(values["registrationFile"]))
                )
                endpoint = registration.endpoint
            else:
                endpoint = endpoint_from_environment(
                    str(values["endpoint"]),
                    username=values.get("username"),
                    password_env=values.get("passwordEnv"),
                    environment=self._environment,
                )
            client = self._client_factory(endpoint)
            self._client = client
            try:
                probe = await probe_service(client, registration=registration)
                if not probe.compatible:
                    raise OpenCodeDiscoveryError("opencode_unsupported_version")
                if epoch != self._lifecycle_epoch:
                    raise RuntimeUnavailableError("OpenCode attach was stopped")
                target = SourceTarget(
                    logical_source(self._config),
                    (
                        registration.instance_id if registration else None,
                        probe.pid,
                        endpoint.url,
                        probe.version,
                    ),
                )
                self._verified = await self._identity_store.calibrate(
                    target,
                    self._fetch_anchor,
                    decision=str(values["sourceDecision"]),
                    confirmation=values.get("sourceConfirmation"),
                )
                if epoch != self._lifecycle_epoch:
                    raise RuntimeUnavailableError("OpenCode attach was stopped")
                # Unscoped Host is an attach-only diagnostic surface. The real
                # supervisor supplies an instance-bound Host; no legacy fallback.
                if isinstance(self._host, RuntimeInstanceHost):
                    self._sync = ReadOnlySync(
                        client=client,
                        host=self._host,
                        identity=self._identity_store,
                        source=self._verified,
                        runtime_id=self._config.runtime_id,
                    )
                    self._sync.start()
                self._service_version = probe.version
            except BaseException:
                self._identity_store.fence()
                self._verified = None
                self._service_version = None
                # Preserve the admission/probe failure. A second cancellation
                # still propagates, but cannot cancel/disown the owned cleanup.
                with suppress(Exception):
                    await self._close_client()
                raise

    async def _fetch_anchor(self, native_id: str) -> dict[str, Any] | None:
        client = self._client
        if client is None:
            raise RuntimeUnavailableError("OpenCode connection is unavailable")
        missing = False
        try:
            response = await client.session_detail(native_id)
        except OpenCodeHTTPError as exc:
            if exc.status_code != 404:
                raise
            missing = True
        if missing:
            return None
        # The HTTP contract is {data: Session.Info}; SourceIdentityStore's
        # fetch callback consumes the inner Info, not the transport envelope.
        if (
            not isinstance(response, dict)
            or response.keys() != {"data"}
            or not isinstance(response["data"], dict)
        ):
            raise OpenCodeProtocolError()
        return response["data"]

    async def stop(self) -> None:
        self._check_loop()
        # Invalidate ongoing probes/ACKs before waiting for lifecycle I/O.
        self._lifecycle_epoch += 1
        self._identity_store.fence()
        self._verified = None
        self._service_version = None
        async with self._lifecycle_lock:
            self._identity_store.fence()
            self._verified = None
            await self._close_client()

    async def _close_client(self) -> None:
        task = self._close_task
        if task is None:
            client = self._client
            if client is None:
                return
            task = asyncio.create_task(self._close_owned_client(client, self._sync))
            self._close_task = task
            task.add_done_callback(_observe_cleanup)
        await asyncio.shield(task)

    async def _close_owned_client(
        self, client: OpenCodeClient, sync: ReadOnlySync | None
    ) -> None:
        await asyncio.sleep(0)  # Register cleanup ownership under eager factories.
        try:
            try:
                if sync is not None:
                    await sync.close()
            finally:
                await client.aclose()
        finally:
            if self._sync is sync:
                self._sync = None
            if self._client is client:
                self._client = None
            self._close_task = None

    def _read_sync(self) -> ReadOnlySync:
        self._check_loop()
        if self._sync is None or self._verified is None:
            raise RuntimeUnavailableError(
                "OpenCode read synchronization is unavailable"
            )
        self._identity_store.assert_current(self._verified)
        return self._sync

    async def resynchronize(
        self, session_id: str | None = None, external_session_id: str | None = None
    ) -> None:
        sync = self._read_sync()
        if session_id is None:
            if external_session_id is not None:
                raise RuntimeInvalidRequestError(
                    "OpenCode native session requires its AA session"
                )
            sync.request()
        else:
            sync.request(sync.resolve(session_id, external_session_id))

    async def get_session_state(
        self, session_id: str, external_session_id: str | None = None
    ) -> SessionState | None:
        sync = self._read_sync()
        try:
            native_id = sync.resolve(session_id, external_session_id)
        except NoticeSnapshotNotReady:
            return None
        return sync.state(native_id)

    async def get_session_notice_snapshot(
        self, session_id: str, external_session_id: str | None = None
    ) -> dict[str, Any]:
        sync = self._read_sync()
        return sync.snapshot(sync.resolve(session_id, external_session_id))


def _observe_cleanup(task: asyncio.Task[None]) -> None:
    # A cancelled caller no longer awaits the task; always retrieve exceptions.
    # No exception text is logged because a custom transport may include secrets.
    if not task.cancelled():
        task.exception()
