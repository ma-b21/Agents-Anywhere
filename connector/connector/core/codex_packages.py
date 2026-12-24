"""Select an already verified Codex SDK/CLI pair before importing any runtime.

A running interpreter never swaps SDK classes. Each release lives in a private
directory, separate from the uv project, the system CLI and the user's CODEX_HOME.
"""

from __future__ import annotations

import atexit
import os
import re
import subprocess
import sys
import sysconfig
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from importlib import metadata
from pathlib import Path

import psutil

from connector.logging import logger
from connector.paths import connector_data_dir

UPDATE_SETTING = "AGENT_CONNECTOR_CODEX_AUTO_UPDATE"
SDK = "openai-codex"
CLI = "openai-codex-cli-bin"
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
LEGACY_MARKER = ".aa-codex-pair"
MARKER = ".aa-codex-approved"
REJECTED = ".aa-codex-rejected"


def policy() -> str:
    value = os.getenv(UPDATE_SETTING, "1").strip().lower()
    if value == "previous":
        return "previous"
    return "auto" if value in {"1", "true", "yes", "on"} else "base"


def package_root() -> Path:
    return (
        connector_data_dir()
        / "codex-packages"
        / f"{sysconfig.get_platform()}-{sys.implementation.cache_tag}"
    )


def version_key(value: str) -> tuple[int, ...]:
    if not VERSION.fullmatch(value):
        raise ValueError("Expected a stable Codex release")
    return tuple(map(int, value.split(".")))


@contextmanager
def exclusive(path: Path, timeout: float = 0) -> Iterator[None]:
    """Do not wait on downloads. Briefly retry only the publication lock."""
    deadline = time.monotonic() + timeout
    with path.open("a+b") as handle:
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)
        yield


def approved(path: Path) -> bool:
    marker = path / MARKER
    try:
        return (
            not path.is_symlink()
            and not path.is_junction()
            and marker.is_file()
            and marker.read_text(encoding="ascii") == path.name
        )
    except (OSError, UnicodeError):
        return False


def releases(root: Path) -> list[Path]:
    return sorted(
        (
            path
            for path in root.iterdir()
            if VERSION.fullmatch(path.name) and approved(path)
        ),
        key=lambda path: version_key(path.name),
        reverse=True,
    )


# Import the same Connector adapter that will consume the new SDK. Neither
# credentials nor an app-server are needed to check the binary and its types.
_PROBE = """
import sys, subprocess
from pathlib import Path
from importlib import metadata
release, connector, expected = sys.argv[1:]
sys.path[:0] = [release, connector]
import codex_cli_bin, openai_codex
from connector.runtimes.codex.sdk.client import CodexStartTurnRequest, codex_turn_start_params
for module in (codex_cli_bin, openai_codex):
    if not Path(module.__file__).resolve().is_relative_to(Path(release).resolve()):
        sys.exit(1)
for dist in ('openai-codex', 'openai-codex-cli-bin'):
    if metadata.version(dist) != expected:
        sys.exit(1)
from openai_codex import AsyncCodex, CodexConfig
client = AsyncCodex(CodexConfig(
    codex_bin=None, env={}, client_name='agents_anywhere_connector',
    client_title='Agents Anywhere Connector',
))
params = codex_turn_start_params(CodexStartTurnRequest('probe', 'probe', effort='high'))
if params.model_dump(mode='json', by_alias=True).get('effort') != 'high':
    sys.exit(1)
binary = codex_cli_bin.bundled_codex_path()
if not binary.resolve().is_relative_to(Path(release).resolve()):
    sys.exit(1)
result = subprocess.check_output([str(binary), '--version'], timeout=8, text=True)
if result.strip() not in ('codex-cli ' + expected, 'codex ' + expected):
    sys.exit(1)
"""


def verify_pair(path: Path, version: str) -> bool:
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                _PROBE,
                str(path),
                str(Path(__file__).resolve().parents[2]),
                version,
            ],
            cwd=path,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=15,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def in_use(path: Path) -> bool:
    return any(psutil.pid_exists(int(pin.suffix[1:])) for pin in path.glob(".in-use.*"))


def retire_unused(paths: list[Path], staging: Path) -> None:
    """Atomically detach old releases. Only delete them outside the lock."""
    for path in paths[2:]:
        try:
            if in_use(path):
                continue
            path.rename(staging / path.name)
        except (OSError, ValueError, OverflowError):
            continue


def activate() -> None:
    """Called once by the start/rpc entrypoints, before loading any SDK types."""
    choice = policy()
    if choice == "base" or {"openai_codex", "codex_cli_bin"} & sys.modules.keys():
        return
    pinned: dict[Path, Path] = {}
    try:
        root = package_root()
        if not root.is_dir():
            return
        base = version_key(metadata.version(SDK))
        with exclusive(root / ".publish", timeout=2):
            options = [p for p in releases(root) if version_key(p.name) > base]
            if choice == "previous":
                options = options[1:]
            for path in options[:2]:
                pin = path / f".in-use.{os.getpid()}"
                pin.touch()
                pinned[path] = pin
        for path in tuple(pinned):
            if not verify_pair(path, path.name):
                with suppress(OSError):
                    (path / REJECTED).touch()
                logger.warning("Codex {} failed startup validation", path.name)
                continue
            with suppress(OSError):
                (path / REJECTED).unlink(missing_ok=True)
            atexit.register(_unpin, pinned.pop(path))
            sys.path.insert(0, str(path))
            logger.info("Using managed Codex SDK and CLI {}", path.name)
            return
    except (OSError, ValueError, metadata.PackageNotFoundError):
        logger.warning("Using project Codex packages, managed release unavailable")
    finally:
        for pin in pinned.values():
            _unpin(pin)


def _unpin(pin: Path) -> None:
    with suppress(OSError):
        pin.unlink(missing_ok=True)
