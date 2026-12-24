from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from connector.runtime_protocol import (
    AgentRuntime,
    RuntimeConfig,
    RuntimeConfigSchema,
    RuntimeHostClient,
    RuntimeInvalidRequestError,
    RuntimeProvider,
    RuntimeResourceClaim,
    RuntimeSourceKey,
    RuntimeTypeDescriptor,
)
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.provider_config import (
    config_schema,
    logical_source,
    normalize_config,
    writes_enabled,
)
from connector.runtimes.opencode.service import OpenCodeServiceLauncher
from connector.runtimes.opencode.version import (
    BASELINE_VERSION,
    SUPPORTED_VERSION_RANGE,
)

ClientFactory = Callable[[OpenCodeEndpoint], OpenCodeClient]


class OpenCodeProvider(RuntimeProvider):
    runtime_type = "opencode"
    display_name = "OpenCode"
    description = "Reuse a compatible local OpenCode 2.x service or start a local CLI"
    implementation_type = "local-service"

    def __init__(
        self,
        *,
        client_factory: ClientFactory = OpenCodeClient,
        environment: Mapping[str, str] | None = None,
        service_launcher: OpenCodeServiceLauncher | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._environment = environment
        self._service_launcher = service_launcher or OpenCodeServiceLauncher()

    async def discover(self) -> RuntimeTypeDescriptor:
        return RuntimeTypeDescriptor(
            runtime_type=self.runtime_type,
            display_name=self.display_name,
            description=self.description,
            implementation_type=self.implementation_type,
            available=True,
            config_schema=config_schema(),
            instance_policy="single",
            max_instances=1,
            metadata={
                "attachOnly": False,
                "supportedVersion": SUPPORTED_VERSION_RANGE,
                "protocolBaseline": BASELINE_VERSION,
                "synchronizationReady": True,
                "readOnly": not writes_enabled(self._environment),
            },
        )

    async def get_config_schema(self) -> RuntimeConfigSchema:
        return config_schema()

    async def validate_config(self, values: Mapping[str, Any]) -> RuntimeConfig:
        return normalize_config(values, environment=self._environment)

    async def create_runtime(
        self, config: RuntimeConfig, host: RuntimeHostClient
    ) -> AgentRuntime:
        from connector.runtimes.opencode.runtime import OpenCodeRuntime

        if config.runtime != self.runtime_type or not config.runtime_id:
            raise RuntimeInvalidRequestError(
                "OpenCode runtime requires an instance-bound configuration"
            )
        return OpenCodeRuntime(
            config=config,
            host=host,
            client_factory=self._client_factory,
            environment=self._environment,
            service_launcher=self._service_launcher,
        )

    def resource_claims(
        self, config: RuntimeConfig
    ) -> tuple[RuntimeResourceClaim, ...]:
        claims = [
            RuntimeResourceClaim(
                kind="opencode_source",
                key=logical_source(config),
                label="OpenCode local source",
            )
        ]
        if config.values["connectionMode"] == "endpoint":
            claims.append(
                RuntimeResourceClaim(
                    kind="opencode_endpoint",
                    key=str(config.values["endpoint"]),
                    label="OpenCode loopback endpoint",
                )
            )
        return tuple(claims)

    def session_source_key(self, config: RuntimeConfig) -> RuntimeSourceKey:
        return RuntimeSourceKey(kind="opencode_source", key=logical_source(config))
