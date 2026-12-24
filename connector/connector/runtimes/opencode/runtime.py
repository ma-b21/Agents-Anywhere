from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from connector.runtime_protocol import (
    CAPABILITY_CATALOG_AGENT,
    CAPABILITY_CATALOG_MODEL,
    CAPABILITY_RUNTIME_ATTACHMENT,
    CAPABILITY_SESSION_COMMANDS,
    CAPABILITY_SESSION_INTERACTION_APPROVAL,
    CAPABILITY_SESSION_INTERRUPT,
    CAPABILITY_SESSION_SEND_MESSAGE,
    CAPABILITY_SESSION_STEER,
    AgentRuntime,
    RuntimeCapability,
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
from connector.runtimes.opencode import commands
from connector.runtimes.opencode.attachments import capability_metadata
from connector.runtimes.opencode.catalog import ProjectCatalogs
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.control import OpenCodeControl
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
from connector.runtimes.opencode.interactions import respond
from connector.runtimes.opencode.provider_config import logical_source
from connector.runtimes.opencode.read_sync import ReadOnlySync
from connector.runtimes.opencode.service import OpenCodeServiceLauncher

_CAPABILITY_REVISION = 4


def _session_action_available(capability: str, state: SessionState) -> bool:
    idle = state.status in ("idle", "error")
    active = state.metadata.get("processActive") is True
    if capability == CAPABILITY_RUNTIME_ATTACHMENT:
        return idle or (state.status == "running" and active)
    if capability == CAPABILITY_SESSION_INTERACTION_APPROVAL:
        return state.status == "waiting_approval"
    if capability == CAPABILITY_SESSION_INTERRUPT:
        return active and state.status in ("running", "waiting_approval")
    if capability == CAPABILITY_SESSION_STEER:
        return active and state.status == "running"
    return idle and capability in (
        CAPABILITY_SESSION_SEND_MESSAGE,
        CAPABILITY_SESSION_COMMANDS,
        CAPABILITY_CATALOG_MODEL,
        CAPABILITY_CATALOG_AGENT,
    )


class OpenCodeRuntime(AgentRuntime):
    def __init__(
        self,
        *,
        config: RuntimeConfig,
        host: RuntimeHostClient,
        client_factory: Callable[[OpenCodeEndpoint], OpenCodeClient] = OpenCodeClient,
        environment: Mapping[str, str] | None = None,
        service_launcher: OpenCodeServiceLauncher | None = None,
    ) -> None:
        self._config = config
        self._host = host
        self._client_factory = client_factory
        self._environment = environment
        # Local opt-in until the native P0b acceptance and client rollout are
        # complete. A Server feature header cannot bypass this safety gate.
        self._writes_enabled = (os.environ if environment is None else environment).get(
            "AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES"
        ) == "1"
        self._service_launcher = service_launcher or OpenCodeServiceLauncher()
        self._client: OpenCodeClient | None = None
        self._sync: ReadOnlySync | None = None
        self._control: OpenCodeControl | None = None
        self._catalogs: ProjectCatalogs | None = None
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
        ready = (
            self._writes_enabled
            and self._control is not None
            and self._verified is not None
            and self._close_task is None
            and self._sync is not None
            and not self._sync._terminal
            and not self._sync._closed
        )
        return RuntimeCapabilitySet(
            runtime="opencode",
            revision=_CAPABILITY_REVISION,
            capabilities=tuple(
                RuntimeCapability(
                    capability_id=capability,
                    scope="runtime",
                    runtime="opencode",
                    runtime_id=self._config.runtime_id,
                    available=ready,
                    metadata=capability_metadata()
                    if capability == CAPABILITY_RUNTIME_ATTACHMENT
                    else {"editLastMessage": True}
                    if capability == CAPABILITY_SESSION_SEND_MESSAGE
                    else {},
                    unavailable_reason=None if ready else "opencode_control_not_ready",
                )
                for capability in (
                    CAPABILITY_SESSION_SEND_MESSAGE,
                    CAPABILITY_SESSION_STEER,
                    CAPABILITY_SESSION_INTERRUPT,
                    *(
                        (
                            CAPABILITY_RUNTIME_ATTACHMENT,
                            CAPABILITY_SESSION_COMMANDS,
                            CAPABILITY_CATALOG_MODEL,
                            CAPABILITY_CATALOG_AGENT,
                            CAPABILITY_SESSION_INTERACTION_APPROVAL,
                        )
                        if ready
                        else ()
                    ),
                )
            )
            if self._sync is not None
            else (),
            metadata={
                "readOnly": not ready,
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
                path = Path(str(values["registrationFile"]))
                if values.get("startupMode", "auto") == "auto":

                    def guard() -> None:
                        if epoch != self._lifecycle_epoch:
                            raise RuntimeUnavailableError("OpenCode attach was stopped")

                    registration = await self._service_launcher.ensure_registration(
                        path,
                        environment=os.environ
                        if self._environment is None
                        else self._environment,
                        configured=values.get("executablePath"),
                        kv=self._host.runtime_kv,
                        client_factory=self._client_factory,
                        guard=guard,
                    )
                else:
                    registration = await asyncio.to_thread(read_registration, path)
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
                if registration is not None:
                    self._service_launcher.remember_version(
                        registration.path, probe.version, self._host.runtime_kv
                    )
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
                        interactions_enabled=self._writes_enabled,
                        host=self._host,
                        identity=self._identity_store,
                        source=self._verified,
                        runtime_id=self._config.runtime_id,
                    )
                    self._sync.start()
                    self._control = OpenCodeControl(
                        client=client,
                        identity=self._identity_store,
                        source=self._verified,
                        runtime_id=self._config.runtime_id,
                        guard=self._read_sync,
                        request=self._sync.request,
                        download=self._host.attachment_download,
                    )
                    self._catalogs = ProjectCatalogs(self._control)
                    self._sync.on_catalog_change = self._catalogs.clear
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
                self._control = None
                self._catalogs = None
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
        self._sync._check()
        return self._sync

    def _write_control(self):
        self._read_sync()
        if not self._writes_enabled:
            raise RuntimeUnavailableError(
                "OpenCode native write acceptance is required; local write gate is closed"
            )
        if self._control is None:
            raise RuntimeUnavailableError("OpenCode native controls are unavailable")
        self._control.check()
        return self._control

    async def get_session_capabilities(self, session_id, external_session_id=None):
        runtime = await self.get_runtime_capabilities()
        available = False
        state = None
        control = self._control
        if control is not None:
            native = control.resolve(session_id, external_session_id, owned=False)
            binding = self._identity_store.controls.binding(
                self._verified.generation, native
            )
            available = (
                binding is not None
                and binding["takeover"]
                and binding["confirmed"]
                and not binding["frozen"]
            )
            if available and self._writes_enabled:
                state = await self._read_sync().rpc_state(native)
                control.check()
                binding = self._identity_store.controls.binding(
                    self._verified.generation, native
                )
                available = bool(
                    binding
                    and binding["takeover"]
                    and binding["confirmed"]
                    and not binding["frozen"]
                )
        return RuntimeCapabilitySet(
            runtime="opencode",
            revision=_CAPABILITY_REVISION,
            session_id=session_id,
            capabilities=tuple(
                RuntimeCapability(
                    capability_id=cap.capability_id,
                    scope="session",
                    runtime="opencode",
                    session_id=session_id,
                    runtime_id=self._config.runtime_id,
                    metadata=cap.metadata,
                    available=bool(
                        cap.available
                        and available
                        and state is not None
                        and _session_action_available(cap.capability_id, state)
                    ),
                    allowed=available,
                    unavailable_reason=None if available else "takeover_required",
                )
                for cap in runtime.capabilities
            ),
            metadata={"readOnly": not (available and self._writes_enabled)},
        )

    async def list_commands(
        self, session_id, external_session_id=None, query=None, limit=50
    ):
        return await commands.list_commands(
            self._write_control(), session_id, external_session_id, query, limit
        )

    async def execute_command(
        self,
        session_id,
        command,
        external_session_id=None,
        raw=None,
        args=(),
        client_command_id=None,
    ):
        return await commands.execute_command(
            self._write_control(),
            session_id,
            external_session_id,
            command,
            raw,
            args,
            client_command_id,
        )

    async def respond_interaction(
        self, session_id, notice_id, action_id, input_data=None
    ):
        return await respond(
            self._write_control(), session_id, notice_id, action_id, input_data
        )

    def _project_catalogs(self):
        self._read_sync()
        if self._catalogs is None:
            raise RuntimeUnavailableError("OpenCode catalog is unavailable")
        return self._catalogs

    async def list_model_catalog(self, query=None, limit=100):
        return await self._project_catalogs().list("model", query=query, limit=limit)

    async def list_model_catalog_for_context(
        self, context, query=None, limit=100, refresh=False
    ):
        return await self._project_catalogs().list(
            "model", context, query, limit, refresh
        )

    async def list_agent_catalog(
        self, context=None, query=None, limit=100, refresh=False
    ):
        return await self._project_catalogs().list(
            "agent", context, query, limit, refresh
        )

    async def update_session_selections(
        self, session_id, external_session_id, selections
    ):
        return await self._write_control().update_selections(
            session_id, external_session_id, selections
        )

    async def create_and_start_session(
        self,
        session_id,
        content,
        title=None,
        cwd=None,
        selections=None,
        attachments=(),
        client_message_id=None,
        runtime_options=None,
    ):
        return await self._write_control().create(
            session_id,
            content,
            title=title,
            cwd=cwd,
            selections=selections,
            attachments=attachments,
            client_message_id=client_message_id,
            runtime_options=runtime_options,
        )

    async def start_turn(
        self,
        session_id,
        external_session_id,
        content,
        selections=None,
        attachments=(),
        client_message_id=None,
        cwd=None,
    ):
        return await self._write_control().send(
            session_id,
            external_session_id,
            content,
            selections=selections,
            attachments=attachments,
            client_message_id=client_message_id,
            cwd=cwd,
        )

    async def edit_last_message(
        self,
        session_id,
        external_session_id,
        target_item_id,
        *,
        content=None,
        selections=None,
        attachments=(),
        client_message_id=None,
        cwd=None,
    ):
        control = self._write_control()
        if content is None:
            return await control.interrupt(
                session_id,
                target_item_id=target_item_id,
                expected_native=external_session_id,
            )
        return await control.send(
            session_id,
            external_session_id,
            content,
            selections=selections,
            attachments=attachments,
            client_message_id=client_message_id,
            cwd=cwd,
            target_item_id=target_item_id,
        )

    async def steer_turn(
        self,
        session_id,
        external_session_id,
        content,
        attachments=(),
        client_message_id=None,
    ):
        return await self._write_control().send(
            session_id,
            external_session_id,
            content,
            attachments=attachments,
            client_message_id=client_message_id,
            delivery="steer",
        )

    async def interrupt_session(self, session_id, reason=None):
        return await self._write_control().interrupt(session_id)

    async def set_session_takeover(self, session_id, external_session_id, takeover):
        return await self._write_control().takeover(
            session_id, external_session_id, takeover
        )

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
            sync.request(sync.resolve(session_id, external_session_id), resend=True)

    async def get_session_state(
        self, session_id: str, external_session_id: str | None = None
    ) -> SessionState | None:
        sync = self._read_sync()
        try:
            native_id = sync.resolve(session_id, external_session_id)
        except NoticeSnapshotNotReady:
            return None
        return await sync.rpc_state(native_id)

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
