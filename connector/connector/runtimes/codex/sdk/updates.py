"""Background checks and user-approved updates for the SDK-supplied Codex, never for external binaries."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil

from connector.core import codex_packages as packages
from connector.logging import logger

INTERVAL = 24 * 60 * 60


def paired_version(requirements: str) -> str:
    """Accept exactly the two public, hash-locked stable wheels from uv."""
    names = {packages.SDK, packages.CLI}
    versions: set[str] = set()
    for line in requirements.replace("\\\r\n", " ").replace("\\\n", " ").splitlines():
        if not line.strip():
            continue
        spec, *hashes = line.split()
        name, _, version = spec.partition("==")
        if (
            name not in names
            or not hashes
            or any(not re.fullmatch(r"--hash=sha256:[a-f0-9]{64}", h) for h in hashes)
        ):
            raise ValueError("Unexpected SDK package resolution")
        packages.version_key(version)
        names.remove(name)
        versions.add(version)
    if names or len(versions) != 1:
        raise ValueError("Codex Python SDK and CLI do not have a matching release")
    return versions.pop()


async def _uv(uv: str, root: Path, operation: list[str], requirements: str) -> str:
    # Do not forward a per-runtime environment (model gateway, Codex home, etc.).
    # The native executable handles TLS, package selection and wheel integrity.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "PROGRAMFILES",
            "COMSPEC",
            "PATHEXT",
            "TEMP",
            "TMP",
            "TMPDIR",
            "HOME",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "XDG_CACHE_HOME",
            "UV_CACHE_DIR",
            "UV_OFFLINE",
            "HTTPS_PROXY",
            "NO_PROXY",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "LANG",
            "LC_ALL",
        }
    }
    process = await asyncio.create_subprocess_exec(
        uv,
        "--no-config",
        "pip",
        *operation,
        "--python",
        sys.executable,
        "--no-sources",
        "--no-deps",
        "--only-binary",
        ":all:",
        "--default-index",
        "https://pypi.org/simple",
        "--quiet",
        cwd=root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        async with asyncio.timeout(90 if operation[0] == "compile" else 3600):
            stdout, _ = await process.communicate(requirements.encode())
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError("Codex package manager failed")
    return stdout.decode()


def _publish(root: Path, target: Path, version: str) -> None:
    (target / packages.MARKER).write_text(version, encoding="ascii")
    with packages.exclusive(root / ".publish", timeout=2):
        destination = root / version
        if destination.exists():
            # A pre-consent release or a failed boot may be repaired, but never
            # replace a pinned release or an unrelated directory.
            if (
                destination.is_symlink()
                or destination.is_junction()
                or not (destination / packages.LEGACY_MARKER).is_file()
                and not (
                    packages.approved(destination)
                    and (destination / packages.REJECTED).is_file()
                )
                or packages.in_use(destination)
            ):
                raise RuntimeError("Cannot replace existing Codex installation")
            destination.rename(target.parent / "replaced")
        target.rename(destination)
        packages.retire_unused(packages.releases(root), target.parent)


async def _finish_worker(fn, *args):
    # to_thread cannot stop an in-flight filesystem operation. Let it release
    # all handles before the caller removes the temporary release.
    worker = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


def _find_uv() -> str | None:
    return shutil.which("uv") or (
        shutil.which(os.environ["UV"]) if os.environ.get("UV") else None
    )


async def check_for_updates() -> float:
    if packages.policy() != "auto":
        return INTERVAL
    uv = _find_uv()
    if not uv:
        logger.debug("Skipping Codex updates because uv is not available")
        return INTERVAL
    root = packages.package_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with packages.exclusive(root / ".check"):
        stamp = root / ".last-check"
        now = time.time()
        if stamp.is_file():
            elapsed = now - stamp.stat().st_mtime
            if 0 <= elapsed < INTERVAL:
                return INTERVAL - elapsed
        stamp.touch()
        requirements = await _uv(
            uv,
            root,
            [
                "compile",
                "-",
                "--no-annotate",
                "--no-header",
                "--generate-hashes",
                "--refresh",
                "--prerelease",
                "disallow",
            ],
            f"{packages.SDK}\n{packages.CLI}\n",
        )
        paired_version(requirements)
        # The daily check publishes metadata only. Approval is bound to this
        # exact version and these hashes, even if PyPI changes during download.
        candidate = root / ".candidate.tmp"
        candidate.write_text(requirements, encoding="ascii", newline="\n")
        # Keep the accepted offer visible until its installation finishes.
        # A busy writer retains its offer until the next check.
        with packages.exclusive(root / ".install"):
            candidate.replace(root / ".candidate")
    return INTERVAL


def _candidate(root: Path) -> tuple[str, str]:
    requirements = (root / ".candidate").read_text(encoding="ascii")
    return paired_version(requirements), requirements


@contextmanager
def _installing(root: Path, version: str):
    marker = root / f".installing-{version}.{os.getpid()}"
    marker.touch()
    try:
        yield
    finally:
        marker.unlink(missing_ok=True)


def update_status() -> dict[str, str]:
    if packages.policy() != "auto":
        return {"state": "off"}
    root = packages.package_root()
    try:
        current = metadata.version(packages.SDK)
        reply = {"currentVersion": current}
        version, _ = _candidate(root)
        if packages.version_key(version) <= packages.version_key(current):
            return {**reply, "state": "current"}
        reply["version"] = version
        target = root / version
        rejected = (target / packages.REJECTED).exists()
        if packages.approved(target) and not rejected:
            return {**reply, "state": "ready"}
        if any(
            psutil.pid_exists(int(pin.suffix[1:]))
            for pin in root.glob(f".installing-{version}.*")
        ):
            return {**reply, "state": "installing"}
        failed = rejected or (root / f".failed-{version}").exists()
        return {**reply, "state": "failed" if failed else "available"}
    except (ValueError, OSError, metadata.PackageNotFoundError):
        return {"state": "unavailable"}


async def install_update(expected: str) -> None:
    """Called only after a user accepts the displayed version, never by the timer."""
    if packages.policy() != "auto":
        return
    root = packages.package_root()
    packages.version_key(expected)
    with packages.exclusive(root / ".install"), _installing(root, expected):
        version, requirements = _candidate(root)
        if (
            version != expected
            or packages.version_key(version)
            <= packages.version_key(metadata.version(packages.SDK))
            or (
                packages.approved(root / version)
                and not (root / version / packages.REJECTED).exists()
            )
        ):
            return
        failed = root / f".failed-{version}"
        failed.unlink(missing_ok=True)
        try:
            uv = _find_uv()
            if not uv:
                raise RuntimeError("uv unavailable")
            tmp = TemporaryDirectory(dir=root, prefix=".staging-")
            try:
                target = Path(tmp.name) / "pair"
                await _uv(
                    uv,
                    root,
                    [
                        "install",
                        "-r",
                        "-",
                        "--target",
                        str(target),
                        "--require-hashes",
                        "--link-mode",
                        "copy",
                    ],
                    requirements,
                )
                if not await _finish_worker(packages.verify_pair, target, version):
                    raise RuntimeError("Codex update failed validation")
                await _finish_worker(_publish, root, target, version)
            finally:
                await _finish_worker(tmp.cleanup)
            logger.info("Verified Codex {} for next Connector start", version)
        except (OSError, RuntimeError, ValueError):
            failed.touch()
            raise


async def run_install(expected: str) -> None:
    try:
        await install_update(expected)
    except (OSError, RuntimeError, ValueError, metadata.PackageNotFoundError) as exc:
        logger.warning("Could not stage Codex update ({})", type(exc).__name__)


async def update_loop() -> None:
    while packages.policy() == "auto":
        try:
            delay = await check_for_updates()
        except (
            OSError,
            RuntimeError,
            ValueError,
            metadata.PackageNotFoundError,
        ) as exc:
            # A worker or its cleanup can also fail during cancellation.
            # Never convert a stop into another 24-hour wait.
            task = asyncio.current_task()
            if task and task.cancelling():
                raise asyncio.CancelledError from exc
            # Offline, concurrent updater or incompatible packages are nonfatal.
            logger.warning(
                "Keeping current Codex installation ({})", type(exc).__name__
            )
            delay = INTERVAL
        await asyncio.sleep(delay)
