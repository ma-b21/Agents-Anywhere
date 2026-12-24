"""Windows short transactions shared by the Python and Electron writers."""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from connector.core import runtime_owner
from connector.core.runtime_owner import state_lock, state_transaction

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows named pipes")

DESKTOP_LOCK = (
    Path(__file__).resolve().parents[2]
    / "desktop-workbench/electron/machine-state-lock.ts"
)


@pytest.fixture(scope="module")
def node():
    executable = shutil.which("node")
    if not executable or not DESKTOP_LOCK.is_file():
        pytest.skip("Cross-client test needs the Desktop sources and Node.js")
    version = subprocess.check_output(
        [executable, "-p", "process.versions.node"], text=True
    )
    if tuple(map(int, version.strip().split(".")[:2])) < (22, 13):
        pytest.skip("Use project Node.js 22.21.1 or newer for TypeScript strip support")
    return executable


def node_command(node, path, body, *extra):
    script = (
        """
        import fs from "node:fs"
        const { withMachineStateLock: lock } = await import(process.argv[1])
        const file = process.argv[2]
    """
        + body
    )
    return [
        node,
        "--experimental-strip-types",
        "--input-type=module",
        "-e",
        script,
        DESKTOP_LOCK.as_uri(),
        str(path),
        *map(str, extra),
    ]


def run_node(node, path, body):
    result = subprocess.run(
        node_command(node, path, body),
        check=False,
        timeout=12,
        text=True,
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@contextmanager
def node_owner(node, path):
    ready = path.parent / "ready"
    command = node_command(
        node,
        path,
        """
        await lock(file, async () => {
            fs.writeFileSync(process.argv[3], "ready")
            await new Promise(r => setTimeout(r, 30000))
        })
    """,
        ready,
    )
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW
    ) as process:
        try:
            deadline = time.monotonic() + 8
            while (
                not ready.exists()
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            assert ready.exists()
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("error", [10013, 10048])
def test_windows_record_ignores_unavailable_legacy_tcp_port(
    tmp_path, monkeypatch, error
):
    def unavailable(*args):
        raise OSError(error, "The legacy port cannot be bound")

    monkeypatch.setattr(runtime_owner, "_claim_state_lock", unavailable)
    path = tmp_path / "home" / ".agents-anywhere" / "connector-runtime.json"
    with state_transaction(path) as state:
        state["future"] = {"ok": True}
    assert runtime_owner.read_state(path)["future"]["ok"]
    assert runtime_owner.read_state(path)["legacyMachineMigrated"]


def test_legacy_port_is_not_part_of_either_windows_lock(node, tmp_path):
    path = tmp_path / "connector-runtime.json"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unrelated:
        unrelated.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            unrelated.bind(("127.0.0.1", runtime_owner.state_lock_port(path)))
            unrelated.listen()
        except OSError as exc:
            if exc.winerror not in (10013, 10048):
                raise
            # Windows or another process already owns this synthetic port.
        with state_lock(path, timeout=0.1):
            pass
        assert (
            run_node(node, path, "await lock(file, () => console.log('ok'), 100)")
            == "ok"
        )


def test_python_excludes_desktop_even_for_windows_aliases_and_releases(node, tmp_path):
    path = tmp_path / "有 空格" / "Connector-RUNTIME.json"
    alias = path.with_name(path.name.lower())
    probe = """
        try { await lock(file, () => console.log('entered'), 120) }
        catch (error) { if (!error.message.includes('busy')) throw error; console.log('busy') }
    """
    with state_lock(path):
        assert run_node(node, alias, probe) == "busy"
        assert run_node(node, path.with_name("independent.json"), probe) == "entered"
        with pytest.raises(RuntimeError, match="busy"), state_lock(alias, timeout=0):
            pytest.fail("nested owner entered")
    assert run_node(node, alias, probe) == "entered"


def test_node_excludes_python_and_crash_releases_waiter(node, tmp_path):
    path = tmp_path / "机器 Record.json"
    alias = path.with_name(path.name.upper())

    def wait():
        with state_lock(alias, timeout=3):
            return True

    with ThreadPoolExecutor(max_workers=1) as pool, node_owner(node, path) as owner:
        with pytest.raises(RuntimeError, match="busy"), state_lock(alias, timeout=0.1):
            pytest.fail("Python bypassed Node")
        with state_lock(tmp_path / "other.json", timeout=0.1):
            pass
        pending = pool.submit(wait)
        time.sleep(0.12)
        assert not pending.done()
        owner.kill()
        owner.wait(timeout=5)
        assert pending.result(timeout=4)


def test_abrupt_python_exit_and_exception_do_not_strand_electron(node, tmp_path):
    path = tmp_path / "状态.json"
    script = """
import os, sys
from pathlib import Path
from connector.core.runtime_owner import state_lock
with state_lock(Path(sys.argv[1])):
    os._exit(71)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(path)],
        check=False,
        cwd=Path(__file__).resolve().parents[1],
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=8,
    )
    assert result.returncode == 71
    assert (
        run_node(node, path, "await lock(file, () => console.log('ok'), 500)") == "ok"
    )
    with pytest.raises(ValueError, match="update"), state_lock(path):
        raise ValueError("update")
    assert (
        run_node(node, path, "await lock(file, () => console.log('ok'), 500)") == "ok"
    )


@pytest.mark.parametrize("timeout", [-1, float("nan"), float("inf")])
def test_nonfinite_or_negative_timeout_never_starts_an_update(tmp_path, timeout):
    with (
        pytest.raises(ValueError),
        state_lock(tmp_path / "state.json", timeout=timeout),
    ):
        pytest.fail("Invalid timeout")
