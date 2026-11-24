"""Verify all bundled CLI resources before executing the fallback binary."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

from connector.runtimes.opencode.discovery import OpenCodeDiscoveryError
from connector.runtimes.opencode.version import version_is_compatible

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_MAX_FILES = 2048
_MAX_ENTRIES = 4096
_MAX_MANIFEST_BYTES = 1024 * 1024
_DEVICES = {"con", "prn", "aux", "nul"} | {
    f"{prefix}{index}" for prefix in ("com", "lpt") for index in range(1, 10)
}


def _safe_relative(value: str) -> bool:
    parts = value.split("/")
    return (
        1 <= len(value.encode("utf-16-le")) // 2 <= 512
        and not any(char in value for char in '\\<>:"|?*')
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
        and all(
            part not in {"", ".", ".."}
            and not part.endswith((".", " "))
            and part.lower().split(".")[0] not in _DEVICES
            for part in parts
        )
    )


def _regular(details: os.stat_result) -> bool:
    return stat.S_ISREG(details.st_mode) and not (
        getattr(details, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def verify_bundle(path: Path, *, target: str, deadline: float | None = None) -> str:
    """The v2 manifest seals the final, possibly code-signed resource bytes.

    Preparation pins official release provenance. This check enforces the full
    installed resource set, not a claim that a mutable local hash is a signature.
    """

    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise ValueError

    invalid = False
    try:
        root = path.parent
        root_details = root.lstat()
        if (
            root.is_symlink()
            or not stat.S_ISDIR(root_details.st_mode)
            or (
                getattr(root_details, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            )
        ):
            raise ValueError
        manifest = root / "bundle.json"
        if not _regular(manifest.lstat()):
            raise ValueError
        with manifest.open("rb") as stream:
            raw = stream.read(_MAX_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_MANIFEST_BYTES:
            raise ValueError
        document = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(document, dict):
            raise TypeError
        version, files = document.get("version"), document.get("files")
        if (
            type(document.get("formatVersion")) is not int
            or document["formatVersion"] != 2
            or document.get("target") != target
            or not version_is_compatible(version)
            or not isinstance(files, dict)
            or not 2 <= len(files) <= _MAX_FILES
        ):
            raise ValueError
        folded = set()
        for relative, digest in files.items():
            if (
                not _safe_relative(relative)
                or relative.lower() in folded
                or relative.lower() == "bundle.json"
                or not isinstance(digest, str)
                or not _SHA256.fullmatch(digest)
            ):
                raise ValueError
            folded.add(relative.lower())
        if (
            path.name not in files
            or "LICENSE.upstream" not in files
            or document.get("sha256") != files[path.name]
            or document.get("licenseSha256") != files["LICENSE.upstream"]
        ):
            raise ValueError
        pending = [(root, 0)]
        seen = set()
        seen_paths = set()
        entries = 0
        while pending:
            check_deadline()
            directory, depth = pending.pop()
            with os.scandir(directory) as children:
                for child in children:
                    entries += 1
                    if entries > _MAX_ENTRIES:
                        raise ValueError
                    relative = Path(child.path).relative_to(root).as_posix()
                    if not _safe_relative(relative) or relative.lower() in seen_paths:
                        raise ValueError
                    seen_paths.add(relative.lower())
                    details = child.stat(follow_symlinks=False)
                    if child.is_symlink() or (
                        getattr(details, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    ):
                        raise ValueError
                    if stat.S_ISDIR(details.st_mode):
                        if depth >= 32:
                            raise ValueError
                        pending.append((Path(child.path), depth + 1))
                        continue
                    if not _regular(details):
                        raise ValueError
                    if relative == "bundle.json":
                        continue
                    if relative not in files:
                        raise ValueError
                    digest = hashlib.sha256()
                    with open(child.path, "rb") as stream:
                        while block := stream.read(1024 * 1024):
                            check_deadline()
                            digest.update(block)
                    if digest.hexdigest() != files[relative]:
                        raise ValueError
                    seen.add(relative)
        if seen != files.keys():
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        invalid = True
    if invalid:
        raise OpenCodeDiscoveryError("opencode_cli_bundle_invalid")
    return version
