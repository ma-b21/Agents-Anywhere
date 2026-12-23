"""Local-only CLI selection. Never install, upgrade, or execute a desktop GUI."""

from __future__ import annotations

import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import psutil

from connector.launch import launch_target
from connector.runtimes.opencode.bundle import verify_bundle
from connector.runtimes.opencode.discovery import OpenCodeDiscoveryError
from connector.runtimes.opencode.version import release_version, version_is_compatible

_CREATE_SUSPENDED = 0x00000004


@dataclass(frozen=True)
class OpenCodeBinary:
    path: Path
    source: str
    version: str

    def command(self, *args: str) -> list[str]:
        return launch_target(self.source, str(self.path)).command(list(args))


def runtime_target() -> str:
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine
    )
    if arch is None:
        raise OpenCodeDiscoveryError("opencode_cli_platform_unsupported")
    return f"{sys.platform}-{arch}"


def binary_candidates(
    environment: Mapping[str, str], configured: str | None
) -> list[tuple[str, Path]]:
    paths: list[tuple[str, Path]] = []
    if configured is not None:
        paths.append(("configured", Path(configured)))
    found = shutil.which("opencode", path=environment.get("PATH", ""))
    if found:
        paths.append(("system", Path(found)))
    if sys.platform == "win32" and environment.get("LOCALAPPDATA"):
        paths.append(
            (
                "desktop",
                Path(environment["LOCALAPPDATA"])
                / "Programs/ai.opencode.desktop/resources/opencode-cli.exe",
            )
        )
    elif sys.platform == "darwin":
        paths.append(
            (
                "desktop",
                Path("/Applications/OpenCode.app/Contents/Resources/opencode-cli"),
            )
        )
    bundle = environment.get("AGENT_CONNECTOR_OPENCODE_BUNDLE_DIR")
    if bundle:
        paths.append(
            (
                "bundled",
                Path(bundle)
                / runtime_target()
                / ("opencode.exe" if sys.platform == "win32" else "opencode"),
            )
        )
    result = []
    seen = set()
    for source, path in paths:
        # Do not resolve UNC/device paths or relative configured executables.
        if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
            if source == "configured":
                raise OpenCodeDiscoveryError("opencode_cli_invalid_path")
            continue
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            result.append((source, path))
    return result


class _WindowsProbeJob:
    """Own only a --version process tree, including reparented wrapper children."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        declarations = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "OpenProcess": (
                [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD],
                wintypes.HANDLE,
            ),
            "AssignProcessToJobObject": (
                [wintypes.HANDLE, wintypes.HANDLE],
                wintypes.BOOL,
            ),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (arguments, result) in declarations.items():
            method = getattr(self._kernel, name)
            method.argtypes, method.restype = arguments, result
        self._handle = self._kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise OSError

    def assign(self, pid: int) -> None:
        # The child is still CREATE_SUSPENDED, so it cannot escape by spawning
        # and exiting before assignment. Never apply this job to serve/start.
        process = self._kernel.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            raise OSError
        try:
            if not self._kernel.AssignProcessToJobObject(self._handle, process):
                raise OSError
        finally:
            self._kernel.CloseHandle(process)

    def close(self) -> None:
        self._kernel.TerminateJobObject(self._handle, 1)
        self._kernel.CloseHandle(self._handle)


def cli_version(
    path: Path, environment: Mapping[str, str], *, timeout: float = 5.0
) -> str:
    """Bound output and wall time even if a wrapper's child holds stdout open.

    Python >=3.12 supports nonblocking anonymous pipes on Windows. No reader
    thread waits for EOF, and cleanup is confined to this version probe's tree;
    the shared native service is never placed in this process group/job.
    """
    child = None
    job = None
    value = None
    try:
        deadline = time.monotonic() + min(5.0, max(0.0, timeout))
        if time.monotonic() >= deadline:
            raise TimeoutError
        if sys.platform == "win32":
            job = _WindowsProbeJob()
        child = subprocess.Popen(
            launch_target("opencode", str(path)).command(["--version"]),
            env=dict(environment),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=sys.platform != "win32",
            creationflags=(subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED)
            if sys.platform == "win32"
            else 0,
        )
        if job is not None:
            job.assign(child.pid)
            psutil.Process(child.pid).resume()
        assert child.stdout is not None
        os.set_blocking(child.stdout.fileno(), False)
        raw = bytearray()
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError
            try:
                block = os.read(child.stdout.fileno(), 130 - len(raw))
            except BlockingIOError:
                block = None
            if block:
                raw.extend(block)
                if len(raw) > 129:
                    raise ValueError
            elif block == b"" and child.poll() is not None:
                if child.returncode != 0:
                    raise ValueError
                value = raw.decode("ascii").rstrip("\r\n").removeprefix("opencode ")
                if release_version(value) is None:
                    raise ValueError
                break
            time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
    except (
        OSError,
        ValueError,
        UnicodeError,
        subprocess.SubprocessError,
        psutil.Error,
    ):
        value = None
    finally:
        if job is not None:
            job.close()
        if child is not None:
            if sys.platform != "win32":
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                value = None
            if child.stdout is not None:
                child.stdout.close()
    if value is None:
        raise OpenCodeDiscoveryError("opencode_cli_version_failed")
    return value


def select_binary(
    environment: Mapping[str, str],
    configured: str | None = None,
    *,
    minimum: str | None = None,
    timeout: float = 15.0,
) -> OpenCodeBinary:
    deadline = time.monotonic() + max(0.0, timeout)
    choices: list[OpenCodeBinary] = []
    bundles: list[Path] = []
    floor = release_version(minimum)
    for source, path in binary_candidates(environment, configured):
        # A fallback never raises the floor or gets read/executed merely because
        # it shipped with AA. A healthy installed CLI must not depend on it.
        if source == "bundled":
            bundles.append(path)
            continue
        if not path.is_file():
            if source == "configured":
                raise OpenCodeDiscoveryError("opencode_cli_not_found")
            continue
        # An unreadable installed CLI is not permission to downgrade its database.
        version = cli_version(path, environment, timeout=deadline - time.monotonic())
        parsed = release_version(version)
        floor = max(floor or parsed, parsed)
        choices.append(OpenCodeBinary(path, source, version))
    for choice in choices:
        if configured is not None and choice.source != "configured":
            continue
        if (
            version_is_compatible(choice.version)
            and release_version(choice.version) >= floor
        ):
            return choice
    if configured is None:
        for path in bundles:
            if not path.is_file():
                continue
            manifest_version = verify_bundle(
                path, target=runtime_target(), deadline=deadline
            )
            version = cli_version(
                path, environment, timeout=deadline - time.monotonic()
            )
            if release_version(version) != release_version(manifest_version):
                raise OpenCodeDiscoveryError("opencode_cli_bundle_invalid")
            choices.append(OpenCodeBinary(path, "bundled", version))
            if version_is_compatible(version) and release_version(version) >= (
                floor or release_version(version)
            ):
                return choices[-1]
    raise OpenCodeDiscoveryError(
        "opencode_cli_upgrade_required" if choices else "opencode_cli_not_found"
    )
