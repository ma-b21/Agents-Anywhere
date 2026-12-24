"""Cross-process exclusion for Python-only runtime directory publication."""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from connector.core.runtime_owner import state_lock


@contextmanager
def migration_lock(path: Path, timeout: float = 5) -> Iterator[None]:
    """Do not change the machine-state transaction shared with Electron.

    On Windows a reserved or unrelated ephemeral TCP port can permanently
    prevent runtime creation. Only the Python instance migrator takes this
    lock, so use a named mutex for it on every Windows attempt. Switching
    lock types on a bind error would allow two simultaneous owners.
    """
    if sys.platform != "win32":
        with state_lock(path, timeout=timeout):
            yield
        return

    import ctypes
    from ctypes import wintypes

    if not 0 <= timeout <= 0xFFFFFFFE / 1000:
        raise ValueError("Invalid Windows migration timeout")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    canonical = os.path.normcase(str(path.parent.resolve(strict=True) / path.name))
    # Match across Python installations with different filesystem encodings.
    digest = hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()
    name = "Global\\AgentsAnywhere.RuntimeMigration." + digest

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = kernel.WaitForSingleObject(handle, int(1000 * timeout))
        if result == 0x102:  # WAIT_TIMEOUT
            raise RuntimeError("The local Connector record is busy. Please retry.")
        # WAIT_ABANDONED also grants ownership. Publication only renames
        # a fully validated temporary directory. Recheck the target under lock.
        if result not in (0, 0x80):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            if not kernel.ReleaseMutex(handle):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)
