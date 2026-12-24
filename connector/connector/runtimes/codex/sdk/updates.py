"""Background updates for the SDK-supplied Codex, never for external binaries."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory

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
        target.rename(root / version)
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


async def check_for_updates() -> float:
    if packages.policy() != "auto":
        return INTERVAL
    uv = shutil.which("uv") or (
        shutil.which(os.environ["UV"]) if os.environ.get("UV") else None
    )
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
        version = paired_version(requirements)
        if packages.version_key(version) <= packages.version_key(
            metadata.version(packages.SDK)
        ):
            return INTERVAL
        # The previous interpreter may have staged a pair already.
        if (root / version).exists():
            return INTERVAL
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
    return INTERVAL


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
