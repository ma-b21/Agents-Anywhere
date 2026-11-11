"""Bounded, read-only discovery of the official local service registration."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from connector.runtime_protocol.errors import (
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.version import version_is_compatible

REGISTRATION_MAX_BYTES = 64 * 1024


class OpenCodeDiscoveryError(RuntimeUnavailableError):
    """Fixed messages only: registration JSON can contain a service password."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ServiceRegistration:
    path: Path
    endpoint: OpenCodeEndpoint
    pid: int
    instance_id: str | None = None
    version: str | None = None

    @property
    def source_key(self) -> str:
        # This is a logical location, not proof of persistent native DB identity.
        return os.path.normcase(str(self.path))

    @property
    def connection_generation(self) -> tuple[str | None, int, str, str | None]:
        # Credentials rotate independently of data identity; do not hash or expose them.
        return self.instance_id, self.pid, self.endpoint.url, self.version


def registration_path(
    *,
    file: str | Path | None = None,
    environment: Mapping[str, str] | None = None,
    user_home: Path | None = None,
) -> Path:
    invalid = False
    try:
        if file is not None:
            result = Path(file)
        else:
            values = os.environ if environment is None else environment
            state = values.get("XDG_STATE_HOME")
            base = (
                Path(state)
                if state
                else (user_home or Path.home()) / ".local" / "state"
            )
            result = base / "opencode" / "service.json"
    except (OSError, TypeError, ValueError):
        invalid = True
    if invalid:
        raise OpenCodeDiscoveryError("opencode_invalid_registration_path")
    # Lexical checks precede resolve/stat/open: Windows UNC and device names
    # can otherwise touch a network share or block on a named pipe.
    if (
        not result.is_absolute()
        or "\x00" in str(result)
        or str(result).startswith(("\\\\", "//"))
        or result.drive.startswith("\\\\")
    ):
        raise OpenCodeDiscoveryError("opencode_invalid_registration_path")
    try:
        resolved = result.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        invalid = True
    if invalid or str(resolved).startswith(("\\\\", "//")):
        raise OpenCodeDiscoveryError("opencode_invalid_registration_path")
    return resolved


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError


def _optional_string(document: dict[str, Any], key: str, limit: int) -> str | None:
    if key not in document:
        return None
    value = document[key]
    if not isinstance(value, str) or not value or len(value) > limit or "\x00" in value:
        raise ValueError
    value.encode("utf-8")
    return value


def read_registration(path: Path) -> ServiceRegistration:
    """Read exactly one explicit file; never scan, remove or repair registrations."""
    path = registration_path(file=path)
    failure = None
    try:
        details = path.stat()
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_size > REGISTRATION_MAX_BYTES
        ):
            raise OpenCodeDiscoveryError("opencode_invalid_registration")
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
        )
        with os.fdopen(descriptor, "rb") as stream:
            # Recheck the opened handle: a file may have changed after stat().
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise OpenCodeDiscoveryError("opencode_invalid_registration")
            raw = stream.read(REGISTRATION_MAX_BYTES + 1)
    except FileNotFoundError:
        failure = "opencode_service_not_running"
    except OSError:
        failure = "opencode_registration_unreadable"
    if failure is not None:
        raise OpenCodeDiscoveryError(failure)
    if len(raw) > REGISTRATION_MAX_BYTES:
        raise OpenCodeDiscoveryError("opencode_invalid_registration")
    invalid = False
    try:
        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        if not isinstance(document, dict):
            raise TypeError
        pid = document.get("pid")
        if (
            isinstance(pid, bool)
            or not isinstance(pid, int)
            or not 0 <= pid <= 2**53 - 1
        ):
            raise ValueError
        version = _optional_string(document, "version", 128)
        instance_id = _optional_string(document, "id", 512)
        password = document.get("password")
        if "password" in document and not isinstance(password, str):
            raise ValueError
        endpoint = OpenCodeEndpoint(
            document.get("url"),
            username="opencode" if password is not None else None,
            password=password,
        )
    except (ValueError, TypeError, RecursionError, RuntimeInvalidRequestError):
        invalid = True
    if invalid:
        raise OpenCodeDiscoveryError("opencode_invalid_registration")
    return ServiceRegistration(path, endpoint, pid, instance_id, version)


@dataclass(frozen=True)
class ServiceProbe:
    version: str
    pid: int
    compatible: bool
    reason: str | None


class ServiceInfoReader(Protocol):
    @property
    def endpoint(self) -> OpenCodeEndpoint: ...

    async def info(self) -> dict[str, Any]: ...


async def probe_service(
    client: ServiceInfoReader,
    *,
    registration: ServiceRegistration | None = None,
) -> ServiceProbe:
    """Read health from the exact resolved connection, never from advertised URLs.

    Authentication/network errors do not prove source continuity. The Provider
    owns later calibration and may not ingest merely because this probe passed.
    """
    if registration is not None and client.endpoint != registration.endpoint:
        raise OpenCodeDiscoveryError("opencode_registration_connection_mismatch")
    return classify_service_info(await client.info(), registration=registration)


def classify_service_info(
    info: Any,
    *,
    registration: ServiceRegistration | None = None,
) -> ServiceProbe:
    """Classify health only. No metadata or credentials from info are persisted."""
    if not isinstance(info, dict):
        raise OpenCodeDiscoveryError("opencode_invalid_service_info")
    version = info.get("version")
    pid = info.get("pid")
    if (
        not isinstance(version, str)
        or not version
        or len(version) > 128
        or not version.isascii()
        or not version.isprintable()
        or isinstance(pid, bool)
        or not isinstance(pid, int)
        or not 0 <= pid <= 2**53 - 1
    ):
        raise OpenCodeDiscoveryError("opencode_invalid_service_info")
    if registration is not None and (
        registration.pid != pid
        or (registration.version is not None and registration.version != version)
    ):
        raise OpenCodeDiscoveryError("opencode_stale_registration")
    compatible = version_is_compatible(version)
    return ServiceProbe(
        version, pid, compatible, None if compatible else "opencode_unsupported_version"
    )
