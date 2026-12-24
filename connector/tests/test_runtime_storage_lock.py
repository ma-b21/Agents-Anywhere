"""The instance bootstrap lock is independent of the Desktop machine record."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from connector.core import runtime_owner
from connector.core.json_kv import JsonKeyValueStore
from connector.server.runtime_storage import RuntimeStorageManager
from connector.server.sync_state import JsonSyncStateStore

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows migration mutex")


@windows
@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_windows_runtime_storage_needs_no_tcp_port(tmp_path, monkeypatch, error):
    attempts = []

    def unavailable(port, deadline):
        attempts.append(port)
        raise error("cannot bind the synthetic migration port")

    monkeypatch.setattr(runtime_owner, "_claim_state_lock", unavailable)
    legacy = JsonSyncStateStore(tmp_path / "state.json")
    manager = RuntimeStorageManager(legacy, tmp_path / "legacy-kv.json")
    state, kv = manager.prepare("conn_test", "rti_opencode")
    assert state.path.is_file() and kv.path.is_file()
    assert not attempts
    # Desktop's shared record must still use the original protocol.
    with (
        pytest.raises(error, match="migration port"),
        runtime_owner.state_lock(tmp_path / "connector-runtime.json"),
    ):
        pytest.fail("machine record lock was bypassed")
    assert len(attempts) == 1


@contextmanager
def _holder(path, *, legacy_encoding=False):
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from connector.server.runtime_storage_lock import migration_lock\n"
        "with migration_lock(Path(sys.argv[1])):\n"
        "    Path(sys.argv[2]).touch()\n"
        "    time.sleep(30)\n"
    )
    ready = path.parent / "owner.started"
    with subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(path), str(ready)],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONLEGACYWINDOWSFSENCODING": "1"}
        if legacy_encoding
        else None,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                assert process.poll() is None
                time.sleep(0.02)
            assert ready.exists()
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@windows
def test_migration_excludes_other_process_and_releases_on_crash(tmp_path):
    from connector.server.runtime_storage_lock import migration_lock

    lock = tmp_path / ".rti_中文.migration.lock"
    alias = lock.with_name(lock.name.upper())
    with _holder(lock, legacy_encoding=True):
        with migration_lock(tmp_path / ".rti_other.migration.lock", timeout=0.2):
            pass
        with (
            pytest.raises(RuntimeError, match="busy"),
            migration_lock(alias, timeout=0.1),
        ):
            pytest.fail("second process entered the migration")
    with migration_lock(alias, timeout=0.5):
        assert not lock.exists()


@windows
def test_abandoned_migration_is_recovered_by_a_waiter(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from connector.server.runtime_storage_lock import migration_lock

    lock = tmp_path / ".rti_test.migration.lock"
    started = Event()

    def wait():
        started.set()
        with migration_lock(lock, timeout=4):
            return True

    with ThreadPoolExecutor(max_workers=1) as executor, _holder(lock) as owner:
        future = executor.submit(wait)
        assert started.wait(2)
        time.sleep(0.15)
        assert not future.done()
        owner.kill()
        owner.wait(timeout=3)
        assert future.result(timeout=3)
    with migration_lock(lock, timeout=0):
        pass


def test_failed_migration_releases_lock_and_leaves_no_lock_file(tmp_path):
    from connector.server.runtime_storage_lock import migration_lock

    lock = tmp_path / "nested" / ".rti_test.migration.lock"
    with pytest.raises(ValueError, match="synthetic"), migration_lock(lock):
        raise ValueError("synthetic")
    with migration_lock(lock):
        assert lock.parent.is_dir() and not lock.exists()


@windows
@pytest.mark.parametrize("timeout", [-1, float("inf"), float("nan"), 2**32])
def test_migration_wait_cannot_wrap_to_an_infinite_timeout(tmp_path, timeout):
    from connector.server.runtime_storage_lock import migration_lock

    with (
        pytest.raises(ValueError, match="timeout"),
        migration_lock(tmp_path / "test.lock", timeout=timeout),
    ):
        pytest.fail("invalid timeout admitted")


@windows
def test_racing_legacy_migration_cannot_replace_published_state(tmp_path, monkeypatch):
    # An older Connector may still hold its TCP lock at publication time.
    # Windows rename must fail closed, clean up only our copy, and allow retry.
    target = tmp_path / "conn" / "rti_test"
    manager = RuntimeStorageManager(
        JsonSyncStateStore(tmp_path / "state.json"), tmp_path / "legacy-kv.json"
    )
    rename = Path.rename
    first = tmp_path / "legacy-ready"
    first.mkdir()
    (first / "sync-state.json").write_text('{"version":1,"states":{}}')
    JsonKeyValueStore(first / "kv.json").set("winner", {"source": "legacy"})

    def race(source, destination):
        if destination == target:
            rename(first, target)
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", race)
    with pytest.raises(FileExistsError):
        manager.prepare("conn", "rti_test")
    assert list(target.parent.iterdir()) == [target]
    _, kv = manager.prepare("conn", "rti_test")
    assert kv.get("winner") == {"source": "legacy"}
