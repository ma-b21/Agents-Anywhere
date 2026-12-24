from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from connector.core import codex_packages as packages
from connector.runtimes.codex.sdk import client, updates

DIGEST = " --hash=sha256:" + "1" * 64
PAIR = (
    "openai-codex==0.201.0 \\\n   "
    + DIGEST
    + "\nopenai-codex-cli-bin==0.201.0"
    + DIGEST
    + "\n"
)


@pytest.fixture
def root(monkeypatch, tmp_path):
    monkeypatch.setenv(packages.UPDATE_SETTING, "1")
    monkeypatch.setattr(packages, "package_root", lambda: tmp_path)
    monkeypatch.setattr(packages.metadata, "version", lambda name: "0.180.0")
    monkeypatch.setattr(updates.shutil, "which", lambda name: "test-uv")
    return tmp_path


def test_accepts_complete_hashed_pair_on_both_platforms():
    assert updates.paired_version(PAIR) == "0.201.0"
    assert updates.paired_version(PAIR.replace("\n", "\r\n")) == "0.201.0"


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        PAIR.splitlines()[0],
        PAIR.replace("201", "202", 1),
        PAIR.replace("201.0", "201.0a1"),
        PAIR.replace("201.0", "201.0.post1"),
        PAIR.replace("201.0", "201.0/other"),
        PAIR.replace("openai-codex-cli-bin", "other"),
        PAIR.replace(DIGEST, ""),
        PAIR.replace("sha256:", "sha1:"),
        PAIR + PAIR,
        PAIR + "--index-url http://localhost\n",
    ],
)
def test_never_installs_unpaired_prerelease_or_extra_requirements(invalid):
    with pytest.raises(ValueError):
        updates.paired_version(invalid)


def release(root, version):
    directory = root / version
    directory.mkdir()
    (directory / packages.MARKER).write_text(version, encoding="ascii")
    return directory


def fake_installer(monkeypatch, requirements=PAIR):
    calls = []

    async def uv(executable, root, args, stdin):
        calls.append(args[0])
        if args[0] == "compile":
            assert "--generate-hashes" in args and "disallow" in args
            assert stdin.splitlines() == [packages.SDK, packages.CLI]
            return requirements
        assert args[0] == "install"
        assert "--require-hashes" in args and stdin == requirements
        target = Path(args[args.index("--target") + 1])
        assert target.parent.parent == root
        target.mkdir()
        (target / "contents").write_text("paired", encoding="ascii")
        return ""

    monkeypatch.setattr(updates, "_uv", uv)
    return calls


def test_approved_update_atomic_daily_and_retains_rollback(root, monkeypatch):
    retired = release(root, "0.181.0")
    previous = release(root, "0.184.0")
    calls = fake_installer(monkeypatch)

    def verify(path, version):
        assert not (root / version).exists()
        assert (path / "contents").is_file()
        return True

    monkeypatch.setattr(packages, "verify_pair", verify)
    path_before = list(sys.path)
    asyncio.run(updates.check_for_updates())
    assert 0 < asyncio.run(updates.check_for_updates()) <= updates.INTERVAL
    assert calls == ["compile"]
    assert updates.update_status() == {
        "state": "available",
        "currentVersion": "0.180.0",
        "version": "0.201.0",
    }
    asyncio.run(updates.install_update("0.202.0"))
    assert calls == ["compile"]
    asyncio.run(updates.install_update("0.201.0"))
    assert updates.update_status()["state"] == "ready"
    asyncio.run(updates.install_update("0.201.0"))
    assert calls == ["compile", "install"]
    assert packages.releases(root) == [root / "0.201.0", previous]
    assert not retired.exists()
    assert sys.path == path_before
    assert not list(root.glob(".staging-*"))


def test_still_running_release_and_unrelated_directories_are_preserved(
    root, monkeypatch
):
    pinned = release(root, "0.181.0")
    pin = pinned / f".in-use.{os.getpid()}"
    pin.touch()
    release(root, "0.184.0")
    release(root, "0.201.0")
    unrelated = root / "0.172.0"
    unrelated.mkdir()
    staging = root / "retired"
    staging.mkdir()
    packages.retire_unused(packages.releases(root), staging)
    assert pinned.exists() and unrelated.exists()
    pin.unlink()
    packages.retire_unused(packages.releases(root), staging)
    assert not pinned.exists() and unrelated.exists()
    assert (staging / pinned.name).exists()


def test_failed_install_or_probe_never_publishes(root, monkeypatch):
    previous = release(root, "0.184.0")
    calls = fake_installer(monkeypatch)
    monkeypatch.setattr(packages, "verify_pair", lambda *a: False)
    asyncio.run(updates.check_for_updates())
    with pytest.raises(RuntimeError, match="validation"):
        asyncio.run(updates.install_update("0.201.0"))
    assert updates.update_status()["state"] == "failed"
    assert packages.releases(root) == [previous]
    assert not list(root.glob(".staging-*"))
    asyncio.run(updates.check_for_updates())
    assert calls == ["compile", "install"]


def test_concurrent_checker_fails_fast_and_recovers(root, monkeypatch):
    calls = fake_installer(monkeypatch, PAIR.replace("201", "173"))
    with packages.exclusive(root / ".check"), pytest.raises(OSError):
        asyncio.run(updates.check_for_updates())
    asyncio.run(updates.check_for_updates())
    assert calls == ["compile"]


@pytest.mark.parametrize("value", ["0", "off", "false", "previous", "invalid"])
def test_disabled_does_not_use_network_or_prepare_directories(root, monkeypatch, value):
    monkeypatch.setenv(packages.UPDATE_SETTING, value)
    calls = fake_installer(monkeypatch)
    asyncio.run(updates.check_for_updates())
    assert not calls and not list(root.iterdir())


@pytest.mark.parametrize(
    ("mode", "failed", "chosen"),
    [
        ("0", False, None),
        ("1", False, "0.201.0"),
        ("previous", False, "0.184.0"),
        ("1", True, "0.184.0"),
    ],
)
def test_boot_respects_policy_and_does_not_downgrade_base(
    root, monkeypatch, mode, failed, chosen
):
    monkeypatch.setenv(packages.UPDATE_SETTING, mode)
    for v in ("0.170.0", "0.184.0", "0.201.0"):
        release(root, v)
    paths = []
    monkeypatch.setattr(
        packages, "sys", SimpleNamespace(path=paths, modules={}, platform=sys.platform)
    )
    monkeypatch.setattr(
        packages, "verify_pair", lambda p, v: not failed or v != "0.201.0"
    )
    packages.activate()
    assert paths == ([str(root / chosen)] if chosen else [])


def test_probe_pins_candidates_without_blocking_publication(root, monkeypatch):
    selected = release(root, "0.190.0")
    paths = []
    monkeypatch.setattr(
        packages, "sys", SimpleNamespace(path=paths, modules={}, platform=sys.platform)
    )

    def concurrent_publish(path, version):
        with packages.exclusive(root / ".publish"):
            release(root, "0.200.0")
            release(root, "0.201.0")
            staging = root / "retired"
            staging.mkdir()
            packages.retire_unused(packages.releases(root), staging)
            assert path == selected and path.is_dir()
        return True

    monkeypatch.setattr(packages, "verify_pair", concurrent_publish)
    packages.activate()
    assert paths == [str(selected)]


def test_cancellation_waits_for_validation_before_removing_staging(root, monkeypatch):
    fake_installer(monkeypatch)
    entered, release_probe = threading.Event(), threading.Event()

    def verify(path, version):
        entered.set()
        assert release_probe.wait(5)
        assert (path / "contents").exists()
        return True

    monkeypatch.setattr(packages, "verify_pair", verify)

    async def run():
        await updates.check_for_updates()
        task = asyncio.create_task(updates.install_update("0.201.0"))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release_probe.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not packages.releases(root) and not list(root.glob(".staging-*"))

    asyncio.run(run())


def test_offline_error_does_not_break_runtime_or_busy_loop(root, monkeypatch):
    calls = []
    delays = []

    async def offline(*args):
        calls.append(True)
        raise TimeoutError("offline")

    async def wait(delay):
        delays.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(updates, "_uv", offline)
    monkeypatch.setattr(updates.asyncio, "sleep", wait)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(updates.update_loop())
    assert len(calls) == 1 and delays == [updates.INTERVAL]


@pytest.mark.parametrize("error", [PermissionError, RuntimeError])
def test_error_during_cancellation_cannot_restart_the_timer(root, monkeypatch, error):
    async def run():
        checking = asyncio.Event()

        async def fail_on_stop():
            checking.set()
            try:
                await asyncio.Event().wait()
            finally:
                raise error("cleanup failed")

        monkeypatch.setattr(updates, "check_for_updates", fail_on_stop)
        task = asyncio.create_task(updates.update_loop())
        await checking.wait()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done and task.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize("managed", [False, True])
def test_runtime_checker_is_scoped_and_cancelled_on_stop(monkeypatch, managed):
    events = []

    async def runner():
        events.append("start")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("cancel")

    monkeypatch.setattr(client, "update_loop", runner)

    async def run():
        adapter = client.CodexSdkClient(SimpleNamespace(), managed_binary=managed)
        await adapter.start(None)
        await asyncio.sleep(0)
        await adapter.stop()
        assert adapter._updates is None

    asyncio.run(run())
    assert events == (["start", "cancel"] if managed else [])


@pytest.mark.parametrize(
    ("values", "system_ok", "managed"),
    [
        ({}, True, False),
        ({}, False, True),
        ({"useSystemCodex": False}, True, True),
        ({"codexExecutablePath": "configured"}, True, False),
        ({"codexExecutablePath": "configured"}, False, False),
    ],
)
def test_update_choice_uses_actual_sdk_configuration(
    monkeypatch, values, system_ok, managed
):
    from connector.runtimes.codex.sdk import binary

    sdk = SimpleNamespace(AsyncCodex=lambda opts: opts, CodexConfig=SimpleNamespace)
    monkeypatch.setattr(client, "_load_codex_sdk", lambda: sdk)
    monkeypatch.setattr(
        client,
        "codex_runtime_environment",
        lambda *_: ({"PATH": "fake"}, binary.LoginShellPathResult(None, None)),
    )
    monkeypatch.setattr(binary, "find_executable_on_path", lambda name, _: name)
    monkeypatch.setattr(
        binary, "codex_version_error", lambda *_: None if system_ok else "error"
    )
    adapter = client.sdk_client_from_config(SimpleNamespace(values=values))
    assert adapter._managed_binary is managed


def test_approval_routes_exact_version_and_never_installs_on_read(root, monkeypatch):
    from connector.runtime_protocol import RuntimeIdentity, RuntimeInvalidRequestError
    from connector.server.runtime_rpc import RuntimeRpcHandler

    calls = fake_installer(monkeypatch)
    monkeypatch.setattr(packages, "verify_pair", lambda *_: True)
    scope = {"runtime": "codex", "runtimeId": "rti_work"}
    approve = {**scope, "version": "0.201.0"}

    async def run():
        await updates.check_for_updates()
        adapter = client.CodexSdkClient(SimpleNamespace(), managed_binary=True)
        instance = SimpleNamespace(
            identity=RuntimeIdentity(
                runtime="codex", runtime_id="rti_work", runtime_version="test"
            ),
            cli_update=adapter.cli_update,
        )
        handler = RuntimeRpcHandler(
            SimpleNamespace(resolve_runtime=lambda *_: instance), SimpleNamespace()
        )
        await adapter.start(None)
        try:
            status = await handler.dispatch("runtime.cliUpdateStatus", scope)
            assert status == {**scope, "update": updates.update_status()}
            assert calls == ["compile"]
            for invalid in (
                scope,
                {**approve, "url": "file://untrusted"},
                {**approve, "version": "0.202.0"},
                {**approve, "version": None},
            ):
                with pytest.raises(RuntimeInvalidRequestError):
                    await handler.dispatch("runtime.cliUpdateInstall", invalid)
            with pytest.raises(RuntimeInvalidRequestError):
                await handler.dispatch("runtime.cliUpdateStatus", approve)
            assert calls == ["compile"]
            result = await asyncio.gather(
                *(
                    handler.dispatch("runtime.cliUpdateInstall", approve)
                    for _ in range(3)
                )
            )
            assert all(r["update"]["state"] in {"installing", "ready"} for r in result)
            await adapter._install
            assert updates.update_status()["state"] == "ready"
            assert calls == ["compile", "install"]
        finally:
            await adapter.stop()

    asyncio.run(run())


def test_external_or_disabled_client_never_installs(root, monkeypatch):
    calls = fake_installer(monkeypatch)

    async def run():
        await updates.check_for_updates()
        for managed in (False, True):
            if managed:
                monkeypatch.setenv(packages.UPDATE_SETTING, "0")
            adapter = client.CodexSdkClient(SimpleNamespace(), managed_binary=managed)
            await adapter.start(None)
            try:
                assert await adapter.cli_update() == {"state": "off"}
                assert await adapter.cli_update("0.201.0") == {"state": "off"}
            finally:
                await adapter.stop()
        assert calls == ["compile"]

    asyncio.run(run())


def test_installer_is_shared_across_managed_instances(root, monkeypatch):
    calls = fake_installer(monkeypatch)
    asyncio.run(updates.check_for_updates())
    with packages.exclusive(root / ".install"), updates._installing(root, "0.201.0"):
        assert updates.update_status()["state"] == "installing"
        asyncio.run(updates.run_install("0.201.0"))
    assert calls == ["compile"]
    assert updates.update_status()["state"] == "available"


def test_read_does_not_take_install_lock_or_report_phantom_writer(root, monkeypatch):
    fake_installer(monkeypatch)
    asyncio.run(updates.check_for_updates())
    with packages.exclusive(root / ".install"):
        assert updates.update_status()["state"] == "available"


@pytest.mark.parametrize("legacy", [False, True])
def test_unapproved_or_broken_release_needs_a_new_click_and_can_be_repaired(
    root, monkeypatch, legacy
):
    path = release(root, "0.201.0")
    if legacy:
        (path / packages.MARKER).rename(path / packages.LEGACY_MARKER)
    calls = fake_installer(monkeypatch)
    paths = []
    monkeypatch.setattr(
        packages, "sys", SimpleNamespace(path=paths, modules={}, platform=sys.platform)
    )
    monkeypatch.setattr(packages, "verify_pair", lambda *_: legacy)
    packages.activate()
    assert not paths
    asyncio.run(updates.check_for_updates())
    assert calls == ["compile"]
    assert updates.update_status()["state"] == ("available" if legacy else "failed")
    monkeypatch.setattr(packages, "verify_pair", lambda *_: True)
    pin = path / f".in-use.{os.getpid()}"
    pin.touch()
    asyncio.run(updates.run_install("0.201.0"))
    assert pin.is_file()
    assert updates.update_status()["state"] == "failed"
    pin.unlink()
    asyncio.run(updates.install_update("0.201.0"))
    assert updates.update_status()["state"] == "ready"
    assert packages.approved(path)


def test_rollover_keeps_approved_version_during_install(root, monkeypatch):
    fake_installer(monkeypatch)
    asyncio.run(updates.check_for_updates())
    (root / ".last-check").unlink()
    fake_installer(monkeypatch, PAIR.replace("201", "202"))
    with packages.exclusive(root / ".install"), updates._installing(root, "0.201.0"):
        with pytest.raises(OSError):
            asyncio.run(updates.check_for_updates())
        assert updates.update_status() == {
            "state": "installing",
            "currentVersion": "0.180.0",
            "version": "0.201.0",
        }
