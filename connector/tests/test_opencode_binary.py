from __future__ import annotations

import hashlib
import json
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from connector.runtimes.opencode import binary
from connector.runtimes.opencode.discovery import OpenCodeDiscoveryError


def candidates(monkeypatch, tmp_path, choices):
    paths = []
    versions = {}
    for source, version in choices:
        path = tmp_path / source / "opencode.exe"
        path.parent.mkdir()
        path.write_bytes(b"synthetic-executable-never-run")
        versions[path] = version
        paths.append((source, path))
        if source == "bundled":
            (path.parent / "LICENSE.upstream").write_bytes(b"MIT synthetic fixture")
            files = {
                item.name: hashlib.sha256(item.read_bytes()).hexdigest()
                for item in path.parent.iterdir()
            }
            (path.parent / "bundle.json").write_text(
                json.dumps(
                    {
                        "formatVersion": 2,
                        "version": version,
                        "target": binary.runtime_target(),
                        "files": files,
                        "sha256": files[path.name],
                        "licenseSha256": files["LICENSE.upstream"],
                    }
                )
            )
    monkeypatch.setattr(binary, "binary_candidates", lambda env, configured: paths)
    monkeypatch.setattr(
        binary, "cli_version", lambda path, env, **kwargs: versions[path]
    )
    return paths


@pytest.mark.parametrize(
    "choices,source",
    [
        (
            [
                ("configured", "2.2.6"),
                ("system", "2.2.6"),
                ("desktop", "2.2.6"),
                ("bundled", "2.2.6"),
            ],
            "configured",
        ),
        ([("system", "2.2.6"), ("desktop", "2.2.6"), ("bundled", "2.2.6")], "system"),
        ([("system", "2.2.5"), ("desktop", "2.2.6"), ("bundled", "2.2.6")], "desktop"),
        ([("bundled", "2.2.6")], "bundled"),
        ([("system", "2.3.0"), ("bundled", "2.2.6")], "system"),
    ],
)
def test_local_candidate_priority_without_known_downgrade(
    monkeypatch, tmp_path, choices, source
):
    paths = candidates(monkeypatch, tmp_path, choices)
    result = binary.select_binary(
        {}, str(paths[0][1]) if source == "configured" else None
    )
    assert result.source == source


@pytest.mark.parametrize(
    "choices,minimum,configured",
    [
        ([("bundled", "2.2.6")], "2.3.0", None),
        ([("system", "3.0.0"), ("bundled", "2.2.6")], None, None),
        ([("configured", "2.2.5"), ("desktop", "2.2.6")], None, "configured"),
    ],
)
def test_known_newer_version_blocks_older_cli_even_when_explicit(
    monkeypatch, tmp_path, choices, minimum, configured
):
    paths = candidates(monkeypatch, tmp_path, choices)
    with pytest.raises(OpenCodeDiscoveryError, match="upgrade_required"):
        binary.select_binary(
            {}, str(paths[0][1]) if configured else None, minimum=minimum
        )


def test_invalid_bundle_is_not_executed(monkeypatch, tmp_path):
    paths = candidates(monkeypatch, tmp_path, [("bundled", "2.2.6")])
    paths[0][1].write_bytes(b"tampered")
    monkeypatch.setattr(
        binary,
        "cli_version",
        lambda *args: pytest.fail("must validate before executing"),
    )
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        binary.select_binary({})


def test_bundle_manifest_version_must_match_executable(monkeypatch, tmp_path):
    candidates(monkeypatch, tmp_path, [("bundled", "2.2.6")])
    monkeypatch.setattr(binary, "cli_version", lambda *args, **kwargs: "2.2.5")
    with pytest.raises(OpenCodeDiscoveryError, match="bundle_invalid"):
        binary.select_binary({})


@pytest.mark.parametrize("corrupt", [False, True])
def test_unused_bundle_never_changes_compatible_installed_choice(
    monkeypatch, tmp_path, corrupt
):
    paths = candidates(
        monkeypatch, tmp_path, [("system", "2.2.5"), ("bundled", "2.3.0")]
    )
    if corrupt:
        paths[1][1].write_bytes(b"tampered-unused-fallback")
    monkeypatch.setattr(
        binary, "verify_bundle", lambda *args, **kwargs: pytest.fail("unused fallback")
    )
    assert binary.select_binary({}).source == "system"


def test_fallback_may_upgrade_old_installed_cli_but_never_downgrade_it(
    monkeypatch, tmp_path
):
    candidates(monkeypatch, tmp_path, [("system", "2.2.4"), ("bundled", "2.2.6")])
    assert binary.select_binary({}).source == "bundled"


def test_selection_passes_a_shared_remaining_budget_to_each_probe(
    monkeypatch, tmp_path
):
    candidates(monkeypatch, tmp_path, [("system", "2.2.5"), ("desktop", "2.2.6")])
    observed = []

    def probe(path, environment, *, timeout):
        observed.append(timeout)
        time.sleep(0.01)
        return "2.2.6"

    monkeypatch.setattr(binary, "cli_version", probe)
    binary.select_binary({}, timeout=0.1)
    assert 0 < observed[1] < observed[0] <= 0.1


def test_configured_missing_or_nonlocal_path_is_not_silently_ignored(tmp_path):
    with pytest.raises(OpenCodeDiscoveryError, match="invalid_path"):
        binary.binary_candidates({}, "relative.exe")
    with pytest.raises(OpenCodeDiscoveryError, match="not_found"):
        binary.select_binary({"PATH": ""}, str(tmp_path / "missing.exe"))


def test_windows_desktop_candidate_is_cli_not_gui(monkeypatch, tmp_path):
    monkeypatch.setattr(binary.sys, "platform", "win32")
    monkeypatch.setattr(binary.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(binary.shutil, "which", lambda *args, **kwargs: None)
    paths = binary.binary_candidates(
        {
            "LOCALAPPDATA": str(tmp_path),
            "AGENT_CONNECTOR_OPENCODE_BUNDLE_DIR": str(tmp_path / "bundle"),
        },
        None,
    )
    assert paths[0] == (
        "desktop",
        tmp_path / "Programs/ai.opencode.desktop/resources/opencode-cli.exe",
    )
    assert paths[1] == ("bundled", tmp_path / "bundle/win32-x64/opencode.exe")


@pytest.mark.parametrize(
    "output,valid",
    [
        ("2.2.6\\n", True),
        ("opencode v2.2.6\\r\\n", True),
        ("v2.3.0+build\\r\\n", True),
        ("x" * 1024, False),
        ("Python 3.13", False),
        ("2.2.6 secret", False),
    ],
)
def test_bounded_real_version_probe_of_synthetic_program(
    monkeypatch, tmp_path, output, valid
):
    # Execute only the already-approved isolated Python interpreter, not OpenCode.
    command = [
        sys.executable,
        "-c",
        f"import sys; sys.stdout.write({output!r}.replace('\\\\n', '\\n').replace('\\\\r', '\\r'))",
    ]
    monkeypatch.setattr(
        binary,
        "launch_target",
        lambda *args: SimpleNamespace(command=lambda args: command),
    )
    if valid:
        assert binary.cli_version(tmp_path / "unused.exe", {}) == output.replace(
            "\\n", "\n"
        ).replace("\\r", "\r").rstrip("\r\n").removeprefix("opencode ")
    else:
        with pytest.raises(OpenCodeDiscoveryError, match="version_failed"):
            binary.cli_version(tmp_path / "unused.exe", {})


@pytest.mark.parametrize("wrapper_exits", [False, True])
def test_probe_timeout_kills_only_synthetic_probe_tree_even_after_wrapper_exit(
    monkeypatch, tmp_path, wrapper_exits
):
    # A wrapper can exit before the descendant releases its inherited stdout.
    # Job membership/process group ownership must outlive that wrapper, without
    # any reader thread, blocking read(), or cleanup applied to shared services.
    pid_file = tmp_path / "probe-descendant.pid"
    program = (
        "import pathlib,subprocess,sys,time; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
        "stdin=subprocess.DEVNULL,stdout=sys.stdout,stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); "
        "print('2.2.6',flush=True); " + ("" if wrapper_exits else "time.sleep(60)")
    )
    monkeypatch.setattr(
        binary,
        "launch_target",
        lambda *args: SimpleNamespace(
            command=lambda args: [sys.executable, "-c", program]
        ),
    )
    started = time.monotonic()
    try:
        with pytest.raises(OpenCodeDiscoveryError, match="version_failed"):
            binary.cli_version(tmp_path / "unused.exe", {}, timeout=1.0)
        assert time.monotonic() - started < 2.5
        assert pid_file.is_file(), "synthetic descendant was never started"
        pid = int(pid_file.read_text())
        try:
            descendant = psutil.Process(pid)
            descendant.wait(timeout=1.0)
        except psutil.NoSuchProcess:
            pass
        except psutil.TimeoutExpired:
            assert descendant.status() == psutil.STATUS_ZOMBIE
    finally:
        # Test failure must not itself leave the synthetic sleeper behind.
        if pid_file.exists():
            try:
                psutil.Process(int(pid_file.read_text())).kill()
            except psutil.NoSuchProcess:
                pass
