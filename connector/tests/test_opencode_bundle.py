from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from types import SimpleNamespace

import pytest

from connector.runtimes.opencode.bundle import verify_bundle
from connector.runtimes.opencode.discovery import OpenCodeDiscoveryError


def bundle(tmp_path):
    root = tmp_path / "bundle"
    (root / "support").mkdir(parents=True)
    executable = root / "opencode.exe"
    executable.write_bytes(b"never-executed-synthetic-cli")
    (root / "LICENSE.upstream").write_bytes(b"MIT fixture")
    (root / "support/native.dll").write_bytes(b"synthetic-dependent-resource")
    files = {
        child.relative_to(root).as_posix(): hashlib.sha256(
            child.read_bytes()
        ).hexdigest()
        for child in root.rglob("*")
        if child.is_file()
    }
    manifest = {
        "formatVersion": 2,
        "target": "win32-x64",
        "version": "2.2.6",
        "sha256": files[executable.name],
        "licenseSha256": files["LICENSE.upstream"],
        "files": files,
    }
    (root / "bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    return executable, manifest


def write_manifest(path, manifest):
    (path.parent / "bundle.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_full_resource_set_is_accepted_without_executing_any_resource(tmp_path):
    path, _ = bundle(tmp_path)
    assert verify_bundle(path, target="win32-x64") == "2.2.6"


@pytest.mark.parametrize("change", ["missing", "tampered", "extra"])
def test_dependent_resource_is_checked_not_only_main_executable(tmp_path, change):
    path, _ = bundle(tmp_path)
    dependency = path.parent / "support/native.dll"
    if change == "missing":
        dependency.unlink()
    elif change == "tampered":
        dependency.write_bytes(b"tampered")
    else:
        (path.parent / "extra.dll").write_bytes(b"unlisted")
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")


@pytest.mark.parametrize(
    "key,value",
    [
        ("formatVersion", 1),
        ("formatVersion", True),
        ("target", "linux-x64"),
        ("version", "3.0.0"),
        ("sha256", "f" * 64),
        ("licenseSha256", "f" * 64),
        ("files", []),
    ],
)
def test_invalid_manifest_fields_are_rejected(tmp_path, key, value):
    path, manifest = bundle(tmp_path)
    manifest[key] = value
    write_manifest(path, manifest)
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")


@pytest.mark.parametrize(
    "key",
    [
        "../outside",
        "/absolute",
        "support\\native.dll",
        "C:/outside",
        "./opencode.exe",
        "support//native.dll",
        "OPENCODE.EXE",
        "bundle.json",
        "bad\x00path",
        "bad|path",
        "bad<path",
        "bad?path",
        "support./native.dll",
        "support /native.dll",
        "NUL.dll",
        "support/COM9.dll",
        "x" * 513,
    ],
)
def test_noncanonical_or_case_aliased_manifest_paths_are_rejected(tmp_path, key):
    path, manifest = bundle(tmp_path)
    manifest["files"][key] = "f" * 64
    write_manifest(path, manifest)
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")


def test_duplicate_json_keys_are_rejected(tmp_path):
    path, _ = bundle(tmp_path)
    (path.parent / "bundle.json").write_text('{"formatVersion":2,"formatVersion":2}')
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")


@pytest.mark.parametrize("kind", ["resource", "directory", "root"])
def test_resource_links_are_never_followed(tmp_path, kind):
    path, _ = bundle(tmp_path)
    if kind == "resource":
        original = path.parent / "support/native.dll"
        destination = tmp_path / "elsewhere.dll"
        original.rename(destination)
    elif kind == "directory":
        original = path.parent / "support"
        destination = tmp_path / "elsewhere"
        original.rename(destination)
    else:
        original = path.parent
        destination = tmp_path / "elsewhere"
        original.rename(destination)
    try:
        if sys.platform == "win32" and kind != "resource":
            # Directory junctions need no Windows symlink privilege and exercise
            # the real reparse-point rejection, not merely a mocked attribute.
            import _winapi

            _winapi.CreateJunction(str(destination), str(original))
        else:
            os.symlink(destination, original, target_is_directory=kind != "resource")
    except OSError:
        pytest.skip("creating synthetic symlinks requires OS permission")
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")


def test_manifest_size_file_count_and_elapsed_verification_are_bounded(tmp_path):
    path, manifest = bundle(tmp_path)
    manifest["files"].update({f"extra/{index}.dll": "f" * 64 for index in range(2048)})
    write_manifest(path, manifest)
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")
    (path.parent / "bundle.json").write_bytes(b" " * (1024 * 1024 + 1))
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64", deadline=time.monotonic() - 1)


def test_windows_reparse_point_is_not_accepted_as_a_regular_resource():
    from connector.runtimes.opencode.bundle import _regular

    assert not _regular(
        SimpleNamespace(
            st_mode=stat.S_IFREG,
            st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024),
        )
    )


def test_empty_directory_depth_is_bounded(tmp_path):
    path, _ = bundle(tmp_path)
    deep = path.parent.joinpath(*(["d"] * 33))
    deep.mkdir(parents=True)
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        verify_bundle(path, target="win32-x64")
