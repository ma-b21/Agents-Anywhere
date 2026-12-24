"""Reuse-first native service startup; never stop or repair an external service."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

import psutil

from connector.core.json_kv import JsonKeyValueStore
from connector.runtimes.opencode.binary import OpenCodeBinary, select_binary
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.discovery import (
    OpenCodeDiscoveryError,
    ServiceRegistration,
    probe_service,
    read_registration,
    registration_path,
)
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import OpenCodeHTTPError, OpenCodeTransportError
from connector.runtimes.opencode.version import release_version

_WATERMARK = "opencode.cli.version.v1"
_WATERMARKS = "opencode.cli.versions.v2"
_MAX_WATERMARKS = 64


def spawn_service(
    binary: OpenCodeBinary, environment: Mapping[str, str]
) -> subprocess.Popen:
    """Detached shared service with no inherited pipes or console. No shell interpolation."""
    command = binary.command("serve", "--service", "--hostname", "127.0.0.1")
    if sys.platform == "win32":
        # Electron's emergency taskkill /T would also kill directly detached
        # children. A short-lived hidden launcher exits before service admission,
        # so the shared backend no longer belongs to the Connector's live tree.
        quote = lambda value: "'" + value.replace("'", "''") + "'"
        script = (
            "$ErrorActionPreference = 'Stop'; Start-Process -FilePath "
            + quote(command[0])
            + " -ArgumentList "
            + quote(subprocess.list2cmdline(command[1:]))
            + " -WindowStyle Hidden -ErrorAction Stop"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        command = [
            shutil.which("powershell.exe", path=environment.get("PATH", ""))
            or "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded,
        ]
    return subprocess.Popen(
        command,
        env=dict(environment),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=sys.platform != "win32",
        # DETACHED_PROCESS makes Windows ignore CREATE_NO_WINDOW. In that
        # combination powershell.exe can exit 0 without running Start-Process.
        # The short-lived launcher itself provides the process-tree handoff.
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        )
        if sys.platform == "win32"
        else 0,
    )


class OpenCodeServiceLauncher:
    """One provider-owned contender, retained across failed/cancelled runtime starts."""

    def __init__(
        self,
        *,
        select=select_binary,
        spawn=spawn_service,
        pid_exists=psutil.pid_exists,
        timeout: float = 20.0,
        poll_interval: float = 0.1,
    ):
        self._select = select
        self._spawn = spawn
        self._pid_exists = pid_exists
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._lock = asyncio.Lock()
        self._loop = None
        self._child = None
        self._path = None
        # A Windows launcher exiting 0 means handoff, not that the child died.
        # Keep this evidence independently of poll(), including across retries
        # and cancellation. Only successful admission or a definite failure
        # settles it; elapsed time alone cannot authorize another shared service.
        self._pending_handoff = False

    @staticmethod
    def _path_hash(path: Path) -> str:
        return hashlib.sha256(os.path.normcase(str(path)).encode("utf-8")).hexdigest()

    def remember_version(self, path: Path, version: str, kv: JsonKeyValueStore) -> None:
        if release_version(version) is None:
            raise OpenCodeDiscoveryError("opencode_invalid_service_info")
        versions = self._version_history(kv)
        key = self._path_hash(path)
        previous = versions.get(key)
        if key not in versions and len(versions) >= _MAX_WATERMARKS:
            # Never evict an older location and silently permit a downgrade on
            # returning to it. A single-instance provider rarely needs 64 roots.
            raise OpenCodeDiscoveryError("opencode_cli_version_history_full")
        if release_version(previous) is None or release_version(
            version
        ) > release_version(previous):
            versions[key] = version
        stored = kv.get(_WATERMARKS)
        if stored is None or stored.get("versions") != versions:
            kv.set(_WATERMARKS, {"versions": versions})

    @staticmethod
    def _version_history(kv: JsonKeyValueStore) -> dict[str, str]:
        row = kv.get(_WATERMARKS)
        versions = row.get("versions") if row is not None else {}
        if not isinstance(versions, dict) or len(versions) > _MAX_WATERMARKS:
            raise OpenCodeDiscoveryError("opencode_cli_version_history_invalid")
        versions = dict(versions)
        legacy = kv.get(_WATERMARK)
        if legacy is not None:
            key, version = legacy.get("pathHash"), legacy.get("version")
            if release_version(version) is None or not isinstance(key, str):
                raise OpenCodeDiscoveryError("opencode_cli_version_history_invalid")
            if key not in versions:
                if len(versions) >= _MAX_WATERMARKS:
                    raise OpenCodeDiscoveryError("opencode_cli_version_history_full")
                versions[key] = version
            elif release_version(version) > (
                release_version(versions[key]) or (0, 0, 0)
            ):
                versions[key] = version
        if any(
            not isinstance(key, str)
            or len(key) != 64
            or any(char not in "0123456789abcdef" for char in key)
            or release_version(value) is None
            for key, value in versions.items()
        ):
            raise OpenCodeDiscoveryError("opencode_cli_version_history_invalid")
        return versions

    async def ensure_registration(
        self,
        path: Path,
        *,
        environment: Mapping[str, str],
        configured: str | None,
        kv: JsonKeyValueStore,
        client_factory: Callable[[OpenCodeEndpoint], OpenCodeClient],
        guard: Callable[[], None],
    ) -> ServiceRegistration:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise OpenCodeDiscoveryError("opencode_startup_wrong_loop")
        self._loop = loop
        # One budget covers contention, CLI probes, health HTTP and registration
        # polling, not just the final sleep loop. Cancelled selection is read-only
        # and its worker cannot resume into Popen after the caller has gone away.
        try:
            async with asyncio.timeout(self._timeout):
                return await self._ensure_registration(
                    path,
                    environment=environment,
                    configured=configured,
                    kv=kv,
                    client_factory=client_factory,
                    guard=guard,
                    deadline=loop.time() + self._timeout,
                )
        except TimeoutError:
            raise OpenCodeDiscoveryError("opencode_cli_start_timeout") from None

    async def _ensure_registration(
        self,
        path: Path,
        *,
        environment: Mapping[str, str],
        configured: str | None,
        kv: JsonKeyValueStore,
        client_factory: Callable[[OpenCodeEndpoint], OpenCodeClient],
        guard: Callable[[], None],
        deadline: float,
    ) -> ServiceRegistration:
        loop = asyncio.get_running_loop()
        async with self._lock:
            guard()
            # Native serve --service registers only in its canonical XDG state
            # location. Never silently redirect a custom registration to there.
            default = registration_path(environment=environment)
            can_start = path == default
            versions = self._version_history(kv)
            minimum = versions.get(self._path_hash(path))
            attempted = False
            while True:
                guard()
                registration = None
                try:
                    registration = await asyncio.to_thread(read_registration, path)
                except OpenCodeDiscoveryError as exc:
                    if exc.code != "opencode_service_not_running":
                        raise
                guard()
                if registration is not None:
                    client = client_factory(registration.endpoint)
                    try:
                        probe = await probe_service(client, registration=registration)
                        guard()
                        self.remember_version(path, probe.version, kv)
                        if not probe.compatible:
                            raise OpenCodeDiscoveryError("opencode_unsupported_version")
                        if (
                            sys.platform == "win32"
                            and self._path == path
                            and self._child is not None
                        ):
                            # Finish the launch handshake before admitting a backend
                            # that must survive Connector's process-tree cleanup.
                            while self._child.poll() is None:
                                guard()
                                if loop.time() >= deadline:
                                    raise OpenCodeDiscoveryError(
                                        "opencode_cli_start_timeout"
                                    )
                                await asyncio.sleep(self._poll_interval)
                        if self._path == path:
                            self._pending_handoff = False
                        return registration
                    except OpenCodeHTTPError as exc:
                        # A freshly launched OpenCode can register before /api/info
                        # is ready. Poll within the original launch deadline. An
                        # existing service or a rejected credential is not a launch.
                        if (
                            exc.status_code != 503
                            or self._path != path
                            or not self._pending_handoff
                            or self._child is None
                        ):
                            raise
                    except OpenCodeTransportError as exc:
                        # Timeout/unresponsive is NOT proof of death; never replace.
                        if (
                            exc.reason != "network"
                            or registration.pid <= 0
                            or self._pid_exists(registration.pid)
                        ):
                            raise
                        if release_version(registration.version) is None:
                            raise OpenCodeDiscoveryError(
                                "opencode_stale_registration"
                            ) from None
                        self.remember_version(path, registration.version, kv)
                        if release_version(minimum) is None or release_version(
                            registration.version
                        ) > release_version(minimum):
                            minimum = registration.version
                    finally:
                        await client.aclose()
                if not can_start:
                    raise OpenCodeDiscoveryError(
                        "opencode_auto_start_requires_default_registration"
                    )
                guard()
                if self._child is not None and (
                    self._pending_handoff or self._child.poll() is None
                ):
                    if self._path != path:
                        raise OpenCodeDiscoveryError("opencode_startup_in_progress")
                    attempted = True
                if not attempted:
                    # Reserve capacity before spawning: a full history is not a
                    # reason to launch a process whose safe floor cannot persist.
                    if (
                        self._path_hash(path) not in versions
                        and len(versions) >= _MAX_WATERMARKS
                    ):
                        raise OpenCodeDiscoveryError(
                            "opencode_cli_version_history_full"
                        )
                    # Selection probes are bounded and run off-loop; cancellation
                    # cannot launch a server. Recheck the epoch before Popen.
                    binary = await asyncio.to_thread(
                        self._select,
                        environment,
                        configured,
                        minimum=minimum,
                        timeout=max(0.0, deadline - loop.time()),
                    )
                    guard()
                    if loop.time() >= deadline:
                        raise OpenCodeDiscoveryError("opencode_cli_start_timeout")
                    # Another native client may have registered while --version ran.
                    try:
                        latest = await asyncio.to_thread(read_registration, path)
                    except OpenCodeDiscoveryError as exc:
                        if exc.code != "opencode_service_not_running":
                            raise
                    else:
                        if registration is None or latest != registration:
                            continue
                    guard()
                    if loop.time() >= deadline:
                        raise OpenCodeDiscoveryError("opencode_cli_start_timeout")
                    failed = False
                    try:
                        self._child = self._spawn(binary, environment)
                    except OSError:
                        failed = True
                    if failed:
                        raise OpenCodeDiscoveryError("opencode_cli_start_failed")
                    self._path = path
                    self._pending_handoff = True
                    attempted = True
                # Native service port/incumbent arbitration chooses one process;
                # a clean contender exit can mean another process won the race.
                code = self._child.poll()
                if code is not None and code != 0:
                    self._pending_handoff = False
                    self._child = None
                    self._path = None
                    raise OpenCodeDiscoveryError("opencode_cli_start_failed")
                if loop.time() >= deadline:
                    raise OpenCodeDiscoveryError("opencode_cli_start_timeout")
                await asyncio.sleep(self._poll_interval)
