"""Short Windows record transaction shared with the Desktop named-pipe listener."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def machine_state_pipe(path: Path) -> str:
    """Match path.join(realpath(dirname(file)), basename(file)) in Electron."""
    canonical = str(path.parent.resolve(strict=True) / path.name).lower()
    if canonical.startswith("\\\\?\\unc\\"):
        canonical = "\\\\" + canonical[8:]
    elif canonical.startswith("\\\\?\\"):
        canonical = canonical[4:]
    digest = hashlib.sha256(f"aa-machine-state-v1\n{canonical}".encode()).hexdigest()
    return "\\\\.\\pipe\\AgentsAnywhere.MachineState." + digest


@contextmanager
def windows_state_lock(path: Path, deadline: float) -> Iterator[None]:
    # CPython's Windows API (also used by multiprocessing.connection). There is
    # no data channel: keep the first instance open, never connect or read it.
    import _winapi

    pipe = machine_state_pipe(path)
    reject_remote_clients = 0x00000008
    while True:
        try:
            handle = _winapi.CreateNamedPipe(
                pipe,
                _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE,
                _winapi.PIPE_WAIT | reject_remote_clients,
                1,
                0,
                0,
                0,
                0,
            )
            break
        except OSError as exc:
            # FIRST_PIPE_INSTANCE reports ACCESS_DENIED for an existing pipe.
            if exc.winerror not in (5, _winapi.ERROR_PIPE_BUSY):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    "The local Connector record is busy. Please retry."
                ) from exc
            time.sleep(min(remaining, 0.02))
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)
