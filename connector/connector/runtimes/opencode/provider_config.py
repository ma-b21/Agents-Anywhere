from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from connector.runtime_protocol import (
    RuntimeConfig,
    RuntimeConfigSchema,
    RuntimeInvalidRequestError,
)
from connector.runtimes.opencode.discovery import registration_path
from connector.runtimes.opencode.endpoint import normalize_endpoint
from connector.runtimes.opencode.version import (
    BASELINE_VERSION,
    SUPPORTED_VERSION_RANGE,
)

CONFIG_REVISION = 1


def writes_enabled(environment: Mapping[str, str] | None = None) -> bool:
    """Default to writes. Preserve explicit read-only settings, including invalid values."""
    env = os.environ if environment is None else environment
    return env.get("AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES", "1") == "1"


def config_schema() -> RuntimeConfigSchema:
    return RuntimeConfigSchema(
        runtime="opencode",
        revision=CONFIG_REVISION,
        schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "connectionMode": {
                    "type": "string",
                    "enum": ["discovery", "endpoint"],
                    "title": "Connection mode",
                },
                "startupMode": {
                    "type": "string",
                    "enum": ["auto", "attach"],
                    "title": "Start local CLI if service is absent",
                },
                "executablePath": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "title": "Optional local OpenCode CLI path",
                },
                "registrationFile": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "title": "Local registration file",
                },
                "endpoint": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2048,
                    "title": "Loopback endpoint",
                },
                "username": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 256,
                    "pattern": r"^[^:\x00-\x1f\x7f]+$",
                    "title": "Basic auth username",
                },
                "passwordEnv": {
                    "type": "string",
                    "pattern": r"^[A-Za-z_][A-Za-z0-9_]{0,127}$",
                    "title": "Password environment variable name",
                },
                "sourceId": {
                    "type": "string",
                    "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
                    "title": "Logical source ID",
                },
                "sourceDecision": {
                    "type": "string",
                    "enum": ["none", "continue", "new"],
                    "title": "Source confirmation decision",
                },
                "sourceConfirmation": {
                    "type": "string",
                    "minLength": 64,
                    "maxLength": 64,
                    "pattern": r"^[0-9a-f]{64}$",
                    "title": "Source confirmation code",
                },
            },
        },
        ui_schema={
            "order": [
                "connectionMode",
                "startupMode",
                "executablePath",
                "registrationFile",
                "endpoint",
                "username",
                "passwordEnv",
                "sourceId",
                "sourceDecision",
                "sourceConfirmation",
            ]
        },
        defaults={"connectionMode": "discovery", "sourceDecision": "none"},
        metadata={
            "attachOnly": False,
            "startupModes": ["auto", "attach"],
            "supportedVersion": SUPPORTED_VERSION_RANGE,
            "protocolBaseline": BASELINE_VERSION,
        },
    )


def normalize_config(
    values: Mapping[str, Any],
    *,
    environment: Mapping[str, str] | None = None,
) -> RuntimeConfig:
    info = config_schema()
    if not isinstance(values, Mapping) or not Draft202012Validator(
        info.schema
    ).is_valid(dict(values)):
        raise RuntimeInvalidRequestError("OpenCode configuration is invalid")
    for value in values.values():
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise RuntimeInvalidRequestError("OpenCode configuration is invalid")
        invalid_utf8 = False
        try:
            value.encode("utf-8")
        except UnicodeError:
            invalid_utf8 = True
        if invalid_utf8:
            raise RuntimeInvalidRequestError("OpenCode configuration is invalid")
    result = {**info.defaults, **dict(values)}
    result.setdefault(
        "startupMode", "auto" if result["connectionMode"] == "discovery" else "attach"
    )
    if "executablePath" in result:
        # Reuse the lexical local-path checks. No stat, execution or discovery
        # is performed while validating public configuration.
        result["executablePath"] = str(registration_path(file=result["executablePath"]))
    if result["connectionMode"] == "discovery":
        if any(
            key in result for key in ("endpoint", "username", "passwordEnv", "sourceId")
        ):
            raise RuntimeInvalidRequestError(
                "OpenCode discovery accepts a local registration file only"
            )
        result["registrationFile"] = str(
            registration_path(
                file=result.get("registrationFile"), environment=environment
            )
        )
        if len(result["registrationFile"]) > 4000:
            raise RuntimeInvalidRequestError("OpenCode registration path is too long")
    else:
        if result["startupMode"] != "attach" or "executablePath" in result:
            raise RuntimeInvalidRequestError("OpenCode endpoint mode is attach-only")
        if "registrationFile" in result or "endpoint" not in result:
            raise RuntimeInvalidRequestError(
                "OpenCode endpoint mode requires a loopback endpoint"
            )
        result["endpoint"] = normalize_endpoint(result["endpoint"])
        result.setdefault("sourceId", "default")
        if "username" in result and "passwordEnv" not in result:
            raise RuntimeInvalidRequestError(
                "OpenCode username requires a passwordEnv reference"
            )
        if "passwordEnv" in result:
            result.setdefault("username", "opencode")
            invalid = False
            try:
                result["username"].encode("utf-8")
            except UnicodeError:
                invalid = True
            if invalid:
                raise RuntimeInvalidRequestError(
                    "OpenCode username must be valid UTF-8"
                )
    if (result["sourceDecision"] == "none") != ("sourceConfirmation" not in result):
        raise RuntimeInvalidRequestError(
            "OpenCode source decision and confirmation code must be supplied together"
        )
    return RuntimeConfig(
        runtime="opencode",
        revision=CONFIG_REVISION,
        values=result,
        schema=info.schema,
        ui_schema=info.ui_schema,
        metadata={
            "attachOnly": result["startupMode"] == "attach",
            "readOnly": not writes_enabled(environment),
            "synchronizationReady": True,
            "supportedVersion": SUPPORTED_VERSION_RANGE,
            "protocolBaseline": BASELINE_VERSION,
        },
    )


def logical_source(config: RuntimeConfig) -> str:
    if config.values["connectionMode"] == "discovery":
        return "registration:" + os.path.normcase(
            str(config.values["registrationFile"])
        )
    return "manual:" + str(config.values["sourceId"])
