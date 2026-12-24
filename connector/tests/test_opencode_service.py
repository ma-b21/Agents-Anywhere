from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock

import httpx
import pytest

from connector.core.json_kv import JsonKeyValueStore
from connector.runtimes.opencode.binary import OpenCodeBinary
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.discovery import (
    OpenCodeDiscoveryError,
    read_registration,
)
from connector.runtimes.opencode.errors import OpenCodeHTTPError, OpenCodeTransportError
from connector.runtimes.opencode.service import OpenCodeServiceLauncher, spawn_service


def setup(
    tmp_path, *, status=200, missing=False, pid_live=True, selector=None, spawner=None
):
    environment = {"XDG_STATE_HOME": str(tmp_path / "state"), "PATH": ""}
    path = tmp_path / "state/opencode/service.json"
    path.parent.mkdir(parents=True)
    if not missing:
        write_registration(path)
    clients = []

    def factory(endpoint):
        def handler(request):
            assert request.method == "GET" and request.url.path == "/api/info"
            if status == "network":
                raise httpx.ConnectError("synthetic-secret")
            if status == "timeout":
                raise httpx.ReadTimeout("synthetic-secret")
            return httpx.Response(status, json={"version": "2.2.6", "pid": 4242})

        client = OpenCodeClient(endpoint, transport=httpx.MockTransport(handler))
        clients.append(client)
        return client

    selector = selector or Mock(
        return_value=OpenCodeBinary(
            Path("D:/synthetic/opencode.exe"), "desktop", "2.2.6"
        )
    )
    spawner = spawner or Mock(return_value=SimpleNamespace(poll=lambda: None))
    launcher = OpenCodeServiceLauncher(
        select=selector,
        spawn=spawner,
        pid_exists=lambda pid: pid_live,
        timeout=0.04,
        poll_interval=0.001,
    )
    kwargs = {
        "environment": environment,
        "configured": None,
        "kv": JsonKeyValueStore(tmp_path / "kv.json"),
        "client_factory": factory,
        "guard": lambda: None,
    }
    return launcher, path, kwargs, selector, spawner, clients


def write_registration(path, version="2.2.6", pid=4242):
    path.write_text(
        json.dumps(
            {
                "url": "http://127.0.0.1:43123",
                "pid": pid,
                "version": version,
                "password": "synthetic-secret",
            }
        ),
        encoding="utf-8",
    )


def test_healthy_service_reuses_without_probing_or_spawning_cli(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, clients = setup(tmp_path)
        result = await launcher.ensure_registration(path, **kwargs)
        assert result == read_registration(path)
        select.assert_not_called()
        spawn.assert_not_called()
        assert all(client._closed for client in clients)
        assert "synthetic-secret" not in kwargs["kv"].path.read_text()

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,live", [(401, False), (500, False), ("timeout", False), ("network", True)]
)
def test_auth_failure_live_or_unresponsive_service_never_starts_replacement(
    tmp_path, status, live
):
    async def run():
        launcher, path, kwargs, select, spawn, clients = setup(
            tmp_path, status=status, pid_live=live
        )
        with pytest.raises((OpenCodeHTTPError, OpenCodeTransportError)) as caught:
            await launcher.ensure_registration(path, **kwargs)
        assert "synthetic-secret" not in str(caught.value)
        select.assert_not_called()
        spawn.assert_not_called()
        assert all(client._closed for client in clients)

    asyncio.run(run())


@pytest.mark.parametrize("version", ["2.2.5", "3.0.0"])
def test_mismatched_or_unsupported_registration_never_replaced(tmp_path, version):
    async def run():
        launcher, path, kwargs, select, spawn, clients = setup(tmp_path)
        write_registration(path, version=version)
        with pytest.raises(OpenCodeDiscoveryError):
            await launcher.ensure_registration(path, **kwargs)
        select.assert_not_called()
        spawn.assert_not_called()
        assert all(client._closed for client in clients)

    asyncio.run(run())


def test_missing_service_starts_once_then_returns_native_registration(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, clients = setup(tmp_path, missing=True)

        def start(binary, environment):
            assert environment == kwargs["environment"]
            write_registration(path)
            return SimpleNamespace(poll=lambda: 0)

        spawn.side_effect = start
        first, second = await asyncio.gather(
            launcher.ensure_registration(path, **kwargs),
            launcher.ensure_registration(path, **kwargs),
        )
        assert first == second and first.pid == 4242
        assert spawn.call_count == select.call_count == 1
        assert all(client._closed for client in clients)

    asyncio.run(run())


def test_fresh_registration_can_be_visible_before_service_is_ready(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, clients = setup(tmp_path, missing=True)

        def start(binary, environment):
            write_registration(path)
            return SimpleNamespace(poll=lambda: 0)

        factory = kwargs["client_factory"]

        def probe(endpoint):
            client = factory(endpoint)
            if len(clients) == 1:

                async def starting():
                    raise OpenCodeHTTPError(503)

                client.info = starting
            return client

        spawn.side_effect = start
        kwargs["client_factory"] = probe
        result = await launcher.ensure_registration(path, **kwargs)
        assert result == read_registration(path)
        assert len(clients) == 2 and all(client._closed for client in clients)
        assert select.call_count == spawn.call_count == 1
        assert not launcher._pending_handoff

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,missing", [(503, False), (401, True), (500, True), (503, True)]
)
def test_startup_retry_is_bounded_and_only_for_own_pending_service(
    tmp_path, status, missing
):
    async def run():
        launcher, path, kwargs, select, spawn, clients = setup(
            tmp_path, missing=missing, status=status
        )

        def start(binary, environment):
            write_registration(path)
            return SimpleNamespace(poll=lambda: 0)

        spawn.side_effect = start
        if status == 503 and missing:
            with pytest.raises(
                OpenCodeDiscoveryError, match="opencode_cli_start_timeout"
            ):
                await launcher.ensure_registration(path, **kwargs)
            assert len(clients) > 1
        else:
            with pytest.raises(OpenCodeHTTPError) as caught:
                await launcher.ensure_registration(path, **kwargs)
            assert caught.value.status_code == status and len(clients) == 1
        assert select.call_count == spawn.call_count == int(missing)
        assert all(client._closed for client in clients)

    asyncio.run(run())


def test_timeout_and_retry_retains_single_living_contender(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        for _ in range(2):
            with pytest.raises(
                OpenCodeDiscoveryError, match="opencode_cli_start_timeout"
            ):
                await launcher.ensure_registration(path, **kwargs)
        assert spawn.call_count == select.call_count == 1
        write_registration(path)
        # Finish the short launcher before accepting on Windows.
        launcher._child.poll = lambda: 0
        assert (await launcher.ensure_registration(path, **kwargs)).pid == 4242

    asyncio.run(run())


def test_cancelled_wait_does_not_kill_or_duplicate_shared_candidate(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        task = asyncio.create_task(launcher.ensure_registration(path, **kwargs))
        while not spawn.called:
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        write_registration(path)
        launcher._child.poll = lambda: 0
        await launcher.ensure_registration(path, **kwargs)
        assert spawn.call_count == select.call_count == 1

    asyncio.run(run())


def test_stop_guard_during_selection_prevents_spawn(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        current = True
        original = select.return_value

        def selecting(*args, **options):
            nonlocal current
            current = False
            return original

        select.side_effect = selecting

        def guard():
            if not current:
                raise RuntimeError("stopped")

        kwargs["guard"] = guard
        with pytest.raises(RuntimeError, match="stopped"):
            await launcher.ensure_registration(path, **kwargs)
        spawn.assert_not_called()

    asyncio.run(run())


def test_registration_race_during_version_probe_reuses_other_service(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        binary = select.return_value

        def selecting(*args, **options):
            write_registration(path)
            return binary

        select.side_effect = selecting
        await launcher.ensure_registration(path, **kwargs)
        spawn.assert_not_called()

    asyncio.run(run())


def test_dead_stale_pid_sets_minimum_version_without_deleting_record(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(
            tmp_path, status="network", pid_live=False
        )
        original = path.read_bytes()
        with pytest.raises(OpenCodeDiscoveryError, match="timeout"):
            await launcher.ensure_registration(path, **kwargs)
        select.assert_called_once_with(
            kwargs["environment"], None, minimum="2.2.6", timeout=ANY
        )
        assert path.read_bytes() == original and spawn.call_count == 1

    asyncio.run(run())


def test_saved_version_floor_survives_missing_registration(tmp_path):
    async def run():
        launcher, path, kwargs, select, _, _ = setup(tmp_path, missing=True)
        launcher.remember_version(path, "2.3.0", kwargs["kv"])
        launcher.remember_version(path, "2.2.6", kwargs["kv"])
        with pytest.raises(OpenCodeDiscoveryError, match="timeout"):
            await launcher.ensure_registration(path, **kwargs)
        select.assert_called_once_with(
            kwargs["environment"], None, minimum="2.3.0", timeout=ANY
        )

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_exited_successful_launcher_retains_handoff_across_retries(tmp_path, cancel):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        spawn.return_value.poll = lambda: 0
        if cancel:
            task = asyncio.create_task(launcher.ensure_registration(path, **kwargs))
            while not spawn.called:
                await asyncio.sleep(0.001)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        for _ in range(2):
            with pytest.raises(OpenCodeDiscoveryError, match="start_timeout"):
                await launcher.ensure_registration(path, **kwargs)
        assert spawn.call_count == select.call_count == 1
        assert launcher._pending_handoff
        write_registration(path)
        assert (await launcher.ensure_registration(path, **kwargs)).pid == 4242
        assert not launcher._pending_handoff

    asyncio.run(run())


def test_pending_handoff_blocks_a_different_registration_after_reconfiguration(
    tmp_path,
):
    async def run():
        launcher, path, kwargs, _, spawn, _ = setup(tmp_path, missing=True)
        spawn.return_value.poll = lambda: 0
        with pytest.raises(OpenCodeDiscoveryError, match="start_timeout"):
            await launcher.ensure_registration(path, **kwargs)
        other = tmp_path / "other/opencode/service.json"
        other_kwargs = {
            **kwargs,
            "environment": {"XDG_STATE_HOME": str(tmp_path / "other")},
        }
        with pytest.raises(OpenCodeDiscoveryError, match="startup_in_progress"):
            await launcher.ensure_registration(other, **other_kwargs)
        assert spawn.call_count == 1

    asyncio.run(run())


def test_definite_launcher_failure_allows_a_later_retry(tmp_path):
    async def run():
        launcher, path, kwargs, _, spawn, _ = setup(tmp_path, missing=True)
        spawn.return_value.poll = lambda: 7
        for _ in range(2):
            with pytest.raises(OpenCodeDiscoveryError, match="start_failed"):
                await launcher.ensure_registration(path, **kwargs)
        assert spawn.call_count == 2 and not launcher._pending_handoff

    asyncio.run(run())


def test_per_registration_watermarks_survive_switching_paths_and_legacy_migration(
    tmp_path,
):
    async def run():
        from connector.runtimes.opencode import service

        launcher, path, kwargs, select, _, _ = setup(tmp_path, missing=True)
        kv = kwargs["kv"]
        kv.set(
            service._WATERMARK,
            {"pathHash": launcher._path_hash(path), "version": "2.3.0"},
        )
        launcher.remember_version(tmp_path / "other.json", "2.2.6", kv)
        launcher.remember_version(path, "2.2.5", kv)
        with pytest.raises(OpenCodeDiscoveryError, match="start_timeout"):
            await launcher.ensure_registration(path, **kwargs)
        assert select.call_args.kwargs["minimum"] == "2.3.0"
        history = kv.get(service._WATERMARKS)["versions"]
        assert len(history) == 2 and history[launcher._path_hash(path)] == "2.3.0"

    asyncio.run(run())


def test_full_version_history_never_evicts_existing_paths_or_spawns(tmp_path):
    async def run():
        from connector.runtimes.opencode import service

        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        versions = {
            launcher._path_hash(tmp_path / str(index)): "2.3.0"
            for index in range(service._MAX_WATERMARKS)
        }
        kwargs["kv"].set(service._WATERMARKS, {"versions": versions})
        with pytest.raises(OpenCodeDiscoveryError, match="version_history_full"):
            launcher.remember_version(path, "2.2.6", kwargs["kv"])
        with pytest.raises(OpenCodeDiscoveryError, match="version_history_full"):
            await launcher.ensure_registration(path, **kwargs)
        assert kwargs["kv"].get(service._WATERMARKS)["versions"] == versions
        select.assert_not_called()
        spawn.assert_not_called()

    asyncio.run(run())


def test_overall_deadline_covers_a_stalled_service_probe_and_closes_client(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, clients = setup(tmp_path)
        factory = kwargs["client_factory"]

        def stalled(endpoint):
            client = factory(endpoint)

            async def info():
                await asyncio.sleep(60)

            client.info = info
            return client

        kwargs["client_factory"] = stalled
        with pytest.raises(OpenCodeDiscoveryError, match="start_timeout"):
            await asyncio.wait_for(launcher.ensure_registration(path, **kwargs), 0.3)
        assert clients[-1]._closed
        select.assert_not_called()
        spawn.assert_not_called()

    asyncio.run(run())


def test_cancelled_or_timed_out_selector_cannot_spawn_after_the_worker_finishes(
    tmp_path,
):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        entered, release = threading.Event(), threading.Event()
        selected = select.return_value

        def selecting(*args, **options):
            entered.set()
            assert release.wait(1.0)
            return selected

        select.side_effect = selecting
        task = asyncio.create_task(launcher.ensure_registration(path, **kwargs))
        try:
            with pytest.raises(OpenCodeDiscoveryError, match="start_timeout"):
                await asyncio.wait_for(task, 0.3)
            assert entered.is_set()
        finally:
            release.set()
        await asyncio.sleep(0.02)
        spawn.assert_not_called()

    asyncio.run(run())


def test_custom_missing_registration_and_corrupt_record_do_not_spawn(tmp_path):
    async def run():
        launcher, path, kwargs, select, spawn, _ = setup(tmp_path, missing=True)
        with pytest.raises(OpenCodeDiscoveryError, match="default_registration"):
            await launcher.ensure_registration(tmp_path / "custom.json", **kwargs)
        path.write_text("{bad secret", encoding="utf-8")
        with pytest.raises(OpenCodeDiscoveryError, match="invalid_registration"):
            await launcher.ensure_registration(path, **kwargs)
        select.assert_not_called()
        spawn.assert_not_called()

    asyncio.run(run())


def test_detached_spawn_uses_no_pipes_no_secrets_in_argv_and_windows_handoff(
    monkeypatch,
):
    import base64

    from connector.runtimes.opencode import service

    captured = Mock()
    monkeypatch.setattr(service.subprocess, "Popen", captured)
    binary = OpenCodeBinary(
        Path("D:/中文 目录/odd'$&/opencode.exe"), "configured", "2.2.6"
    )
    spawn_service(binary, {"PATH": "", "SECRET": "synthetic-private"})
    args, options = captured.call_args
    assert (
        options["stdin"]
        == options["stdout"]
        == options["stderr"]
        == service.subprocess.DEVNULL
    )
    assert "synthetic-private" not in repr(args)
    if sys.platform == "win32":
        flags = options["creationflags"]
        assert flags & service.subprocess.CREATE_NO_WINDOW
        assert flags & service.subprocess.CREATE_NEW_PROCESS_GROUP
        assert not flags & service.subprocess.DETACHED_PROCESS
        script = base64.b64decode(args[0][-1]).decode("utf-16-le")
        assert "-WindowStyle Hidden" in script and "-EncodedCommand" in args[0]
        assert "odd''$&" in script and "serve --service --hostname 127.0.0.1" in script
    else:
        assert args[0] == binary.command(
            "serve", "--service", "--hostname", "127.0.0.1"
        )
        assert options["start_new_session"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell handoff")
def test_windows_hidden_launcher_actually_runs_the_requested_program(tmp_path):
    # A successful powershell.exe exit alone does not prove that Start-Process
    # ran. Use a one-shot stand-in, never an installed service or a live profile.
    script = tmp_path / "中文 path '$&.py"
    script.write_text(
        "from pathlib import Path\n"
        "import os, sys\n"
        "assert os.environ['AA_TEST_CHILD'] == 'isolated'\n"
        "assert sys.argv[1:] == ['serve', '--service', '--hostname', '127.0.0.1']\n"
        "Path(__file__).with_suffix('.done').touch()\n",
        encoding="utf-8",
    )
    env = {
        key: os.environ[key]
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SystemDrive")
        if key in os.environ
    }
    system = Path(env["SYSTEMROOT"]) / "System32"
    env["PATH"] = os.pathsep.join([str(system), str(system / "WindowsPowerShell/v1.0")])
    env["AA_TEST_CHILD"] = "isolated"
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        env[key] = str(tmp_path)
    binary = SimpleNamespace(
        command=lambda *args: [sys.executable, "-I", "-S", "-B", str(script), *args]
    )
    with spawn_service(binary, env) as launcher:
        try:
            assert launcher.wait(timeout=10) == 0
        finally:
            if launcher.poll() is None:
                launcher.kill()
    deadline = time.monotonic() + 5
    done = script.with_suffix(".done")
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert done.exists(), "launcher exited without running the CLI"
